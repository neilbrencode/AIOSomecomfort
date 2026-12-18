"""Tests for the shareable timing lines on the ``somecomfort.timing`` logger."""

import asyncio
import datetime
import logging
import re
import socket
import time
import types
import unittest
from unittest import mock

import aiohttp
from aiohttp import web

import aiosomecomfort
from aiosomecomfort.device import Device
from aiosomecomfort.exceptions import (
    APIRateLimited,
    AuthError,
)
from aiosomecomfort.exceptions import ConnectionError as SomeComfortConnectionError

USERNAME = "secret-user@example.com"
PASSWORD = "secret-pass"
COOKIE_VALUE = "cookie-secret-value"
BODY_MARKER = "BODY-MARKER"
DEVICE_ID = "ABC-9%2F87/x"
HUMIDIFIER_ID = "SYNTH-5521"
DEHUMIDIFIER_ID = "SYNTH-5522"
WATCHDOG_SECONDS = 8

# No timing line may contain any of these, at any level.
FORBIDDEN = (
    "secret-user",
    "example.com",
    PASSWORD,
    COOKIE_VALUE,
    BODY_MARKER,
    "ABC-9",
    "87/x",
    "%2F",
    "deviceID=",
    "_=",
    "SYNTH-55",
    "SECRET-77",
    "q=1",
    "SECRET-TYPE",
    "127.0.0.1",
    "5150",
)

# A location whose device ID is a valid saved-list ID (digits only).
SAVED_LOCATION = {"LocationID": 4242, "Devices": [{"DeviceID": 5150, "Name": "T"}]}

LOCATION = {"LocationID": 4242, "Devices": [{"DeviceID": DEVICE_ID, "Name": "T"}]}


class _Recorder(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


class TimingLogTestCase(unittest.IsolatedAsyncioTestCase):
    """A local portal, a client pointed at it, and the timing records it logs."""

    SESSION_TIMEOUT = 5
    CLIENT_TIMEOUT = 5

    async def asyncSetUp(self):
        self.pages = {1: [LOCATION]}
        self.login_status = 200
        self.page_status = 200
        self.stall_page1 = None  # "before-headers" or "after-headers"
        self.page1_reached = asyncio.Event()
        self.release_page1 = asyncio.Event()

        parent = logging.getLogger("somecomfort")
        child = logging.getLogger("somecomfort.timing")
        self.recorder = _Recorder()
        saved = (parent.level, child.level)
        parent.addHandler(self.recorder)
        parent.setLevel(logging.DEBUG)
        child.setLevel(logging.NOTSET)

        def restore():
            parent.removeHandler(self.recorder)
            parent.setLevel(saved[0])
            child.setLevel(saved[1])

        self.addCleanup(restore)
        self.addCleanup(self._check_timing_records)
        self.base_url = await self._start_server()

    # ---- the local portal -------------------------------------------------

    async def _login_post(self, request):
        resp = web.Response(
            status=self.login_status,
            text=f"{BODY_MARKER} login",
            content_type="text/html",
        )
        resp.set_cookie(".ASPXAUTH_TRUEHOME", COOKIE_VALUE)
        return resp

    async def _login_get(self, request):
        return web.Response(text=f"{BODY_MARKER} home", content_type="text/html")

    async def _locations(self, request):
        if getattr(self, "page_html", False):
            return web.Response(text=BODY_MARKER, content_type="text/html")
        page = int(request.query["page"])
        if page == 1:
            self.page1_reached.set()
            if self.stall_page1 == "before-headers":
                await self.release_page1.wait()
            elif self.stall_page1 == "after-headers":
                resp = web.StreamResponse(status=self.page_status)
                resp.content_type = (
                    "application/json" if self.page_status == 200 else "text/plain"
                )
                await resp.prepare(request)
                await self.release_page1.wait()
                return resp
        body = self.pages.get(page, [])
        return web.json_response(body, status=self.page_status)

    async def _thermostat(self, request):
        if "BAD" in request.match_info["tail"]:
            return web.Response(status=500, text=BODY_MARKER)
        return web.json_response(
            {
                "success": True,
                "deviceLive": True,
                "communicationLost": False,
                "latestData": {BODY_MARKER: 1},
            }
        )

    async def _gdata(self, request):
        return web.json_response(
            {
                "Humidifier": {"DeviceID": HUMIDIFIER_ID},
                "Dehumidifier": {"DeviceID": DEHUMIDIFIER_ID},
            }
        )

    async def _json(self, request):
        return web.json_response({"success": 1, BODY_MARKER: 1})

    async def _octet(self, request):
        return web.Response(
            body=BODY_MARKER.encode(), content_type="application/octet-stream"
        )

    async def _weird(self, request):
        return web.Response(text=BODY_MARKER, content_type="application/x-SECRET-TYPE")

    async def _logoff(self, request):
        return web.Response(text=BODY_MARKER, content_type="text/html")

    async def _start_server(self):
        app = web.Application()
        add = app.router.add_route
        add("POST", "/portal", self._login_post)
        add("GET", "/portal", self._login_get)
        add("POST", "/portal/Location/GetLocationListData/", self._locations)
        add("GET", "/portal/Device/CheckDataSession/{tail:.*}", self._thermostat)
        add("POST", "/portal/Device/Menu/GetData", self._gdata)
        add("POST", "/portal/Device/Menu/GetHumData/{tail:.*}", self._json)
        add("POST", "/portal/Device/Menu/GetDehumData/{tail:.*}", self._json)
        add("POST", "/portal/Device/SubmitControlScreenChanges", self._json)
        add("POST", "/portal/Device/Menu/Humidifier", self._octet)
        add("POST", "/portal/Device/Menu/Dehumidifier", self._octet)
        add("POST", "/portal/Other/Thing", self._json)
        add("POST", "/portal/Other/Weird", self._weird)
        add("POST", "/portal/Account/LogOff", self._logoff)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.addAsyncCleanup(runner.cleanup)
        # Release any stalled handler first, so the server can shut down.
        self.addCleanup(self.release_page1.set)
        return f"http://127.0.0.1:{runner.addresses[0][1]}"

    def _make_client(self, base_url=None):
        session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self.SESSION_TIMEOUT)
        )
        self.addAsyncCleanup(session.close)
        client = aiosomecomfort.AIOSomeComfort(
            USERNAME, PASSWORD, timeout=self.CLIENT_TIMEOUT, session=session
        )
        client._baseurl = base_url or self.base_url
        return client

    async def _within_watchdog(self, coro):
        """Await coro, failing instead of hanging if it never finishes."""
        task = asyncio.ensure_future(coro)
        done, _ = await asyncio.wait({task}, timeout=WATCHDOG_SECONDS)
        if not done:
            task.cancel()
            self.fail(f"still waiting after {WATCHDOG_SECONDS} s")
        return task.result()

    # ---- what the timing logger logged ------------------------------------

    def timing_lines(self):
        return [
            r.getMessage()
            for r in self.recorder.records
            if r.name == "somecomfort.timing"
        ]

    def request_lines(self):
        return [line for line in self.timing_lines() if " -> " in line]

    def stage_line(self, name):
        lines = [line for line in self.timing_lines() if line.startswith(f"{name}: ")]
        self.assertEqual(len(lines), 1, self.timing_lines())
        return lines[0]

    def _clear_records(self):
        """Check the records so far against the privacy rules, then drop them."""
        self._check_timing_records()
        self.recorder.records.clear()

    def _check_timing_records(self):
        """Every timing record is DEBUG, has no traceback and leaks nothing."""
        for record in self.recorder.records:
            if record.name != "somecomfort.timing":
                continue
            line = record.getMessage()
            self.assertEqual(record.levelno, logging.DEBUG, line)
            self.assertIsNone(record.exc_info, line)
            self.assertIsNone(record.stack_info, line)
            for forbidden in FORBIDDEN:
                self.assertNotIn(forbidden, line)


class TestStages(TimingLogTestCase):
    async def test_login_logs_two_requests_and_a_summary(self):
        """A login logs its POST and GET, then a summary counting both."""
        client = self._make_client()
        await self._within_watchdog(client.login())
        requests = self.request_lines()
        self.assertEqual(len(requests), 2, requests)
        self.assertRegex(requests[0], r"^POST /portal -> 200 text/html, \d+\.\d s$")
        self.assertRegex(requests[1], r"^GET /portal -> 200 text/html, \d+\.\d s$")
        self.assertRegex(
            self.stage_line("login"), r"^login: ok, 2 requests, \d+\.\d s$"
        )

    async def test_discover_logs_each_page_and_device_request(self):
        """Discovery logs four location pages, two device requests and a summary."""
        client = self._make_client()
        await self._within_watchdog(client.discover())
        requests = self.request_lines()
        pages = [line for line in requests if "GetLocationListData" in line]
        self.assertEqual(
            [re.sub(r", \d+\.\d s$", "", line) for line in pages],
            [
                f"POST /portal/Location/GetLocationListData/ page={page}"
                f" -> 200 application/json, {entries} entries"
                for page, entries in [(1, 1), (2, 0)]
            ],
        )
        self.assertRegex(
            requests[2],
            r"^GET /portal/Device/CheckDataSession/\{id\} -> 200 application/json,",
        )
        self.assertRegex(
            requests[3], r"^POST /portal/Device/Menu/GetData -> 200 application/json,"
        )
        self.assertEqual(len(requests), 4, requests)
        self.assertRegex(
            self.stage_line("discover"),
            r"^discover: ok, 1 locations, 1 devices, 0 skipped, 4 requests, \d+\.\d s$",
        )

    async def test_repeated_discovery_counts_only_its_own_locations(self):
        """Each discovery counts what it found, not everything found so far."""
        client = self._make_client()
        await self._within_watchdog(client.discover())
        self.pages = {1: [dict(LOCATION, LocationID=4343)]}
        self._clear_records()
        await self._within_watchdog(client.discover())
        self.assertRegex(
            self.stage_line("discover"),
            r"^discover: ok, 1 locations, 1 devices, 0 skipped, 4 requests,",
        )
        self.pages = {}
        self._clear_records()
        await self._within_watchdog(client.discover())
        self.assertRegex(
            self.stage_line("discover"),
            r"^discover: ok, 0 locations, 0 devices, 0 skipped, 1 requests,",
        )
        self.assertEqual(sorted(client.locations_by_id), [4242, 4343])

    async def test_a_location_on_two_pages_counts_once(self):
        """A location repeated on a later page is one location, not two."""
        self.pages = {1: [LOCATION], 2: [LOCATION]}
        client = self._make_client()
        await self._within_watchdog(client.discover())
        self.assertRegex(
            self.stage_line("discover"),
            r"^discover: ok, 1 locations, 1 devices, 0 skipped, 7 requests,",
        )

    async def test_failed_discovery_keeps_what_it_found(self):
        """The summary of a failed discovery counts the locations found first."""
        bad = {"LocationID": 5151, "Devices": [{"DeviceID": "BAD-1", "Name": "B"}]}
        self.pages = {1: [LOCATION, bad]}
        client = self._make_client()
        with self.assertRaises(SomeComfortConnectionError):
            await self._within_watchdog(client.discover())
        self.assertRegex(
            self.stage_line("discover"),
            r"^discover: ConnectionError, 1 locations, 1 devices, 0 skipped,"
            r" 5 requests,",
        )

    async def test_location_missing_devices_counts_as_skipped(self):
        """A location the existing KeyError handler drops counts as skipped."""
        self.pages = {1: [{"LocationID": 7}]}
        client = self._make_client()
        await self._within_watchdog(client.discover())
        self.assertIn(", 1 entries, ", self.request_lines()[0])
        self.assertRegex(
            self.stage_line("discover"),
            r"^discover: ok, 0 locations, 0 devices, 1 skipped, 2 requests,",
        )

    async def test_page_that_is_an_object_logs_no_entries(self):
        """A page that is a JSON object logs no entry count and finds nothing."""
        self.pages = {1: {}}
        client = self._make_client()
        await self._within_watchdog(client.discover())
        self.assertRegex(
            self.request_lines()[0],
            r"page=1 -> 200 application/json, \d+\.\d s$",
        )
        self.assertEqual(client.locations_by_id, {})
        self.assertRegex(self.stage_line("discover"), r"^discover: ok, 0 locations,")

    async def test_page_that_is_a_string_logs_no_entries(self):
        """Today a string page is split into characters and discovery raises."""
        self.pages = {1: "ab"}
        client = self._make_client()
        with self.assertRaises(TypeError):
            await self._within_watchdog(client.discover())
        self.assertRegex(
            self.request_lines()[0],
            r"page=1 -> 200 application/json, \d+\.\d s$",
        )
        self.assertRegex(
            self.stage_line("discover"),
            r"^discover: TypeError, 0 locations, 0 devices, 0 skipped, 2 requests,",
        )

    async def test_logoff_logs_one_request(self):
        """Logging off logs one request."""
        client = self._make_client()
        await self._within_watchdog(client.logoff())
        requests = self.request_lines()
        self.assertEqual(len(requests), 1, requests)
        self.assertRegex(requests[0], r"^POST /portal/Account/LogOff -> 200 text/html,")


class TestSavedListStages(TimingLogTestCase):
    """Timing lines for a start from a saved list and for the background check."""

    async def test_a_saved_list_discovery_has_its_own_summary(self):
        """No location requests, two device requests, labelled as a saved list."""
        self.pages = {1: [SAVED_LOCATION]}
        client = self._make_client()
        await self._within_watchdog(client.discover())
        saved = client.location_list
        self.assertIsNotNone(saved)
        self._clear_records()
        cached = self._make_client()
        await self._within_watchdog(cached.discover(location_list=saved))
        requests = self.request_lines()
        self.assertFalse(any("GetLocationListData" in r for r in requests), requests)
        self.assertEqual(len(requests), 2, requests)
        self.assertRegex(
            self.stage_line("discover (saved list)"),
            r"^discover \(saved list\): ok, 1 locations, 1 devices, 0 skipped,"
            r" 2 requests, \d+\.\d s$",
        )

    async def test_the_check_has_its_own_summary(self):
        """get_location_list() logs its pages and a check locations summary."""
        self.pages = {1: [SAVED_LOCATION]}
        client = self._make_client()
        await self._within_watchdog(client.get_location_list())
        pages = [r for r in self.request_lines() if "GetLocationListData" in r]
        self.assertEqual(len(pages), 2, pages)
        self.assertRegex(
            self.stage_line("check locations"),
            r"^check locations: ok, 1 locations, 2 requests, \d+\.\d s$",
        )

    async def test_a_failed_check_names_only_the_type(self):
        """A non-JSON page fails the check by exception type alone."""
        client = self._make_client()
        self.page_html = True
        with self.assertRaises(aiosomecomfort.UnexpectedResponse):
            await self._within_watchdog(client.get_location_list())
        self.assertRegex(
            self.stage_line("check locations"),
            r"^check locations: UnexpectedResponse, 0 locations, 1 requests, ",
        )


class TestFailures(TimingLogTestCase):
    SESSION_TIMEOUT = 0.5
    CLIENT_TIMEOUT = 0.5

    async def test_stalled_location_body_times_out_and_is_logged(self):
        """Both timeouts are short, so this holds with or without fork issue #1."""
        self.stall_page1 = "after-headers"
        client = self._make_client()
        post = mock.patch.object(client._session, "post", wraps=client._session.post)
        with post as spy:
            started = time.monotonic()
            with self.assertRaises(asyncio.TimeoutError):
                await self._within_watchdog(client.discover())
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        (line,) = self.request_lines()
        match = re.fullmatch(
            r"POST /portal/Location/GetLocationListData/ page=1"
            r" -> 200 application/json TimeoutError after (\d+\.\d) s",
            line,
        )
        self.assertIsNotNone(match, line)
        self.assertTrue(0.4 <= float(match.group(1)) <= 2.0, line)
        summary = re.fullmatch(
            r"discover: TimeoutError, 0 locations, 0 devices, 0 skipped,"
            r" 1 requests, (\d+\.\d) s",
            self.stage_line("discover"),
        )
        self.assertIsNotNone(summary, self.timing_lines())
        self.assertTrue(0.4 <= float(summary.group(1)) <= 2.0)
        # The location request's arguments: today's, plus fork issue #1's timeout.
        (call,) = spy.call_args_list
        self.assertEqual(
            call.args, (f"{self.base_url}/portal/Location/GetLocationListData/",)
        )
        self.assertEqual(
            call.kwargs,
            {
                "params": {"page": 1, "filter": ""},
                "timeout": 0.5,
                "headers": client._headers,
            },
        )

    async def test_login_401_logs_the_type_and_never_the_message(self):
        """A failed login logs AuthError, never its message, which names the account."""
        self.login_status = 401
        client = self._make_client()
        with self.assertRaises(AuthError) as caught:
            await self._within_watchdog(client.login())
        self.assertIn(USERNAME, str(caught.exception))
        (line,) = self.request_lines()
        self.assertRegex(line, r"^POST /portal -> 401 text/html AuthError after ")
        self.assertRegex(self.stage_line("login"), r"^login: AuthError, 1 requests, ")
        # The parent logger's existing ERROR line does name the account,
        # which is why only timing lines are safe to share.
        errors = [
            r.getMessage()
            for r in self.recorder.records
            if r.name == "somecomfort" and r.levelno == logging.ERROR
        ]
        self.assertTrue(any(USERNAME in e for e in errors), errors)

    async def test_rate_limited_login_makes_no_request(self):
        """A rate-limited login logs a summary and makes no request."""
        client = self._make_client()
        client._next_login += datetime.timedelta(hours=1)
        with self.assertRaises(APIRateLimited):
            await self._within_watchdog(client.login())
        self.assertEqual(self.request_lines(), [])
        self.assertRegex(
            self.stage_line("login"), r"^login: APIRateLimited, 0 requests, \d+\.\d s$"
        )


class TestConnectionFailure(TimingLogTestCase):
    """Default timeouts: Windows takes about 2 s to refuse a connection."""

    async def test_connection_failure_names_the_aiohttp_exception(self):
        """The summary names the aiohttp error the caller gets as ConnectionError."""
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]
        client = self._make_client(f"http://127.0.0.1:{closed_port}")
        with self.assertRaises(SomeComfortConnectionError) as caught:
            await self._within_watchdog(client.discover())
        cause = type(caught.exception.__cause__).__name__
        self.assertTrue(cause.startswith("Client"), cause)
        self.assertRegex(self.request_lines()[0], rf"page=1 -> {cause} after ")
        self.assertRegex(
            self.stage_line("discover"),
            rf"^discover: {cause}, 0 locations, 0 devices, 0 skipped, 1 requests, ",
        )


class TestTasks(TimingLogTestCase):
    async def test_cancelled_discovery_is_logged_and_restores_the_stage(self):
        """Cancellation is logged, propagates, and restores the caller's stage."""
        self.stall_page1 = "before-headers"
        client = self._make_client()
        outer = types.SimpleNamespace(requests=0, task=None)
        seen_after = []

        async def run():
            aiosomecomfort._CURRENT_STAGE.set(outer)
            try:
                await client.discover()
            finally:
                seen_after.append(aiosomecomfort._CURRENT_STAGE.get())

        task = asyncio.create_task(run())
        await self._within_watchdog(self.page1_reached.wait())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self._within_watchdog(task)
        self.assertEqual(len(seen_after), 1)
        self.assertIs(seen_after[0], outer)
        self.assertEqual(outer.requests, 0)
        (line,) = self.request_lines()
        self.assertRegex(line, r"page=1 -> CancelledError after ")
        self.assertRegex(
            self.stage_line("discover"),
            r"^discover: CancelledError, 0 locations, 0 devices, 0 skipped, 1 requests, ",
        )

    async def test_other_tasks_requests_do_not_count_toward_discovery(self):
        """A request from another task during discovery is not counted in it."""
        self.stall_page1 = "before-headers"
        client = self._make_client()
        discovery = asyncio.create_task(client.discover())
        await self._within_watchdog(self.page1_reached.wait())
        await self._within_watchdog(client.get_thermostat_data(DEVICE_ID))
        self.assertEqual(len(self.request_lines()), 1)
        self.release_page1.set()
        await self._within_watchdog(discovery)
        self.assertRegex(
            self.request_lines()[0],
            r"^GET /portal/Device/CheckDataSession/\{id\} -> 200 application/json, ",
        )
        self.assertEqual(len(self.request_lines()), 5)
        self.assertRegex(
            self.stage_line("discover"),
            r"^discover: ok, 1 locations, 1 devices, 0 skipped, 4 requests, ",
        )

    async def test_tasks_started_inside_a_stage_do_not_count_toward_it(self):
        """A task created during a stage inherits it but is not counted in it."""
        client = self._make_client()
        with aiosomecomfort._StageTimer("discover") as stage:
            child = asyncio.create_task(client.get_thermostat_data(DEVICE_ID))
            await self._within_watchdog(child)
        self.assertEqual(stage.requests, 0)
        self.assertEqual(len(self.request_lines()), 1)


class TestLabels(TimingLogTestCase):
    async def _only_line(self, coro):
        self._clear_records()
        await self._within_watchdog(coro)
        (line,) = self.request_lines()
        return line

    async def test_requests_log_fixed_templates(self):
        """Every request names a fixed template, never a device ID or query."""
        client = self._make_client()
        device = Device(client, None)
        device._deviceid = DEVICE_ID
        device._gdata = {
            "Humidifier": {"DeviceID": HUMIDIFIER_ID},
            "Dehumidifier": {"DeviceID": DEHUMIDIFIER_ID},
        }
        cases = [
            (client.get_data(DEVICE_ID), "POST /portal/Device/Menu/GetData"),
            (
                client.get_thermostat_data(DEVICE_ID),
                "GET /portal/Device/CheckDataSession/{id}",
            ),
            (
                client.get_humidifier_data(DEVICE_ID),
                "POST /portal/Device/Menu/GetHumData/{id}",
            ),
            (
                client.get_dehumidifier_data(DEVICE_ID),
                "POST /portal/Device/Menu/GetDehumData/{id}",
            ),
            (
                client.set_thermostat_settings(HUMIDIFIER_ID, {}),
                "POST /portal/Device/SubmitControlScreenChanges",
            ),
            (device.set_humidifier_auto(), "POST /portal/Device/Menu/Humidifier"),
            (device.set_dehumidifier_auto(), "POST /portal/Device/Menu/Dehumidifier"),
        ]
        for coro, label in cases:
            with self.subTest(label=label):
                line = await self._only_line(coro)
                self.assertTrue(line.startswith(f"{label} -> 200 "), line)

    async def test_unlisted_paths_and_content_types_are_not_logged(self):
        """Unlisted paths, labels and content types are never logged as given."""
        client = self._make_client()
        line = await self._only_line(
            client._post_json(f"{self.base_url}/portal/Other/Thing")
        )
        self.assertTrue(line.startswith("POST <unlisted> -> 200 "), line)
        line = await self._only_line(
            client._post_json(
                f"{self.base_url}/portal/Device/Menu/GetData?deviceID=SECRET-77",
                log_path="/portal/Device/x/SECRET-77?q=1",
            )
        )
        self.assertTrue(line.startswith("POST <unlisted> -> 200 "), line)
        self._clear_records()
        with self.assertRaises(aiosomecomfort.UnexpectedResponse):
            await self._within_watchdog(
                client._post_json(f"{self.base_url}/portal/Other/Weird")
            )
        (line,) = self.request_lines()
        self.assertRegex(line, r"^POST <unlisted> -> 200 other UnexpectedResponse ")


class TestResponseReads(TimingLogTestCase):
    async def test_login_does_not_read_the_second_response_body(self):
        """The login GET's body is still never read."""
        client = self._make_client()
        reads = []
        gets = []
        real_get = client._session.get

        async def get(*args, **kwargs):
            resp = await real_get(*args, **kwargs)
            gets.append(resp.url.path)
            real_read = resp.read

            async def read():
                reads.append(resp.url.path)
                return await real_read()

            resp.read = read
            return resp

        with mock.patch.object(client._session, "get", get):
            await self._within_watchdog(client.login())
        self.assertEqual(gets, ["/portal"])
        self.assertEqual(reads, [])

    async def test_location_error_status_raises_without_reading_the_body(self):
        """A location error status still raises before its body arrives."""
        self.stall_page1 = "after-headers"
        self.page_status = 500
        client = self._make_client()
        started = time.monotonic()
        with self.assertRaises(SomeComfortConnectionError):
            await self._within_watchdog(client.discover())
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertRegex(
            self.request_lines()[0], r"page=1 -> 500 text/plain ConnectionError after "
        )

    async def test_octet_stream_reply_is_still_the_response(self):
        """An octet-stream reply is still returned as the response object."""
        client = self._make_client()
        result = await self._within_watchdog(
            client._post_json(f"{self.base_url}/portal/Device/Menu/Humidifier")
        )
        self.assertIsInstance(result, aiohttp.ClientResponse)
        self.assertRegex(
            self.request_lines()[0],
            r"^POST /portal/Device/Menu/Humidifier -> 200 application/octet-stream, ",
        )


class TestLoggerIsolation(TimingLogTestCase):
    async def test_timing_logger_alone_emits_no_parent_lines(self):
        """Turning on only the timing logger leaves the parent's lines off."""
        logging.getLogger("somecomfort").setLevel(logging.WARNING)
        logging.getLogger("somecomfort.timing").setLevel(logging.DEBUG)
        client = self._make_client()
        await self._within_watchdog(client.login())
        names = {r.name for r in self.recorder.records}
        self.assertEqual(names, {"somecomfort.timing"})
        self.assertEqual(len(self.timing_lines()), 3)

    async def test_parent_at_debug_includes_timing_lines(self):
        """Turning on the parent logger includes the timing lines."""
        client = self._make_client()
        await self._within_watchdog(client.login())
        self.assertEqual(len(self.timing_lines()), 3)
        self.assertTrue(any(r.name == "somecomfort" for r in self.recorder.records))


if __name__ == "__main__":
    unittest.main()

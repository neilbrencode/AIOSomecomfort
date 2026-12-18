"""Tests for analyze_timing.py against a synthetic log with known answers."""

import datetime as dt
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parent))

import analyze_timing

T0 = dt.datetime(2026, 12, 19, 8, 0, 0)
REQ = "GET /portal/Device/CheckDataSession/{id}"


def _at(seconds: float) -> str:
    return (T0 + dt.timedelta(seconds=seconds)).isoformat(
        sep=" ", timespec="milliseconds"
    )


def _line(seconds, logger, message, level="DEBUG"):
    return f"{_at(seconds)} {level} (MainThread) [{logger}] {message}"


def _lib(seconds, message):
    return _line(seconds, "somecomfort.timing", message)


def _update(seconds, message):
    return _line(seconds, "custom_components.honeywell.timing", message)


def _poll(end, took, outcome="live"):
    """A matched request and update ending at `end` (seconds after T0)."""
    return [
        _lib(end, f"{REQ} -> 200 application/json, {took:.1f} s"),
        _update(
            end + 0.05, f"climate update: {outcome}, relogin no, {took + 0.1:.1f} s"
        ),
    ]


class TestBoundariesAndAttribution(unittest.TestCase):
    """One of each case, small enough to count by hand."""

    def setUp(self):
        lines = [
            # Startup: login, then a start from the saved list with its request.
            _lib(10, "login: ok, 2 requests, 9.0 s"),
            _lib(14, f"{REQ} -> 200 application/json, 3.0 s"),
            _lib(
                15,
                "discover (saved list): ok, 1 locations, 1 devices, 0 skipped, 2 requests, 4.0 s",
            ),
            _lib(17, "check locations: ok, 1 locations, 2 requests, 1.0 s"),
        ]
        lines += _poll(100, 0.5)
        lines += _poll(200, 30.0)  # not over 30 s
        lines += _poll(300, 30.1)  # over 30, by 45
        lines += _poll(400, 45.0)  # by 45
        lines += _poll(500, 45.1)  # by 60, not 45
        lines += _poll(600, 60.0)  # by 60
        lines += _poll(700, 60.1, outcome="no live data")  # transport only
        lines += [
            _lib(800, f"{REQ} -> TimeoutError after 60.2 s"),
            _update(800.05, "climate update: TimeoutError, relogin no, 60.3 s"),
            # A 500: ConnectionError, an ordinary failed poll.
            _lib(900, f"{REQ} -> 500 text/html ConnectionError after 0.3 s"),
            _update(900.05, "climate update: ConnectionError, relogin no, 0.4 s"),
            # A re-login: the 401, the login stage, then the second refresh.
            _lib(940, f"{REQ} -> 401 application/json UnauthorizedError after 0.2 s"),
            _lib(950, "login: ok, 2 requests, 9.0 s"),
            _lib(955, f"{REQ} -> 200 application/json, 4.0 s"),
            _update(955.05, "climate update: live, relogin yes, 15.1 s"),
            _line(
                990,
                "homeassistant.components.climate",
                "Updating honeywell climate took longer than the scheduled update interval 0:01:30",
                level="WARNING",
            ),
        ]
        lines += _poll(
            1400, 0.5
        )  # 445 s after the last live update: a gap over 6 minutes
        history = [
            {"state": "heat", "last_changed": _at(0)},
            {"state": "unavailable", "last_changed": _at(1000)},
            {"state": "heat", "last_changed": _at(1100)},
        ]
        self.summary = analyze_timing.summarize(analyze_timing.parse(lines, history))

    def test_denominator_includes_timeouts_and_starts_at_30_1(self):
        """30.1, 45.0, 45.1, 60.0, 60.1 and the timeout: 6, not 30.0."""
        self.assertEqual(
            self.summary["denominator (30.1 s or more, timeouts included)"], 6
        )

    def test_usable_recovery_needs_a_live_update(self):
        """By 45 s: 30.1 and 45.0. By 60 s: those plus 45.1 and 60.0."""
        self.assertEqual(self.summary["recovered by 45 s, usable"], 2)
        self.assertEqual(self.summary["recovered by 60 s, usable"], 4)
        self.assertEqual(self.summary["recovered by 60 s, transport"], 5)

    def test_cut_off_and_other_failures(self):
        """The timeout is cut off; the 500 is another failure, outside the denominator."""
        self.assertEqual(self.summary["cut off at 60 s"], 1)
        self.assertEqual(self.summary["other request failures"], 1)

    def test_startup_and_relogin_requests_are_not_polling(self):
        """The saved-list start's request and the re-login's two are not polling."""
        self.assertEqual(self.summary["startup or stage requests"], 3)
        self.assertEqual(self.summary["updates with a re-login"], 1)
        self.assertEqual(self.summary["polling requests"], 10)

    def test_gaps_warnings_and_availability(self):
        """One late warning, one gap over 6 minutes, one unavailable period."""
        self.assertEqual(
            self.summary["late-update warnings (skipped polls, inferred)"], 1
        )
        self.assertEqual(self.summary["gaps over 6 minutes"], 1)
        self.assertEqual(self.summary["unavailable periods"], 1)

    def test_too_few_slow_requests_is_inconclusive(self):
        """6 slow requests is under the 100-request minimum."""
        self.assertTrue(self.summary["verdict"].startswith("inconclusive"))


class TestVerdict(unittest.TestCase):
    """The thresholds, with enough slow requests to decide."""

    def _summary(self, took_each, timeouts=0):
        lines = []
        for i, took in enumerate(took_each):
            lines += _poll(100 + 90 * i, took)
        base = 100 + 90 * len(took_each)
        for i in range(timeouts):
            lines += [
                _lib(base + 90 * i, f"{REQ} -> TimeoutError after 60.2 s"),
                _update(
                    base + 90 * i + 0.05,
                    "climate update: TimeoutError, relogin no, 60.3 s",
                ),
            ]
        return analyze_timing.summarize(analyze_timing.parse(lines))

    def test_60_90_works_and_45_is_enough(self):
        """100 slow requests, all recovered by 45 s, all live."""
        summary = self._summary([40.0] * 100)
        self.assertEqual(summary["verdict"], "60/90 works; 45 s would be enough")

    def test_60_90_works_but_45_is_not_enough(self):
        """Recovered by 60 s but mostly after 45 s."""
        summary = self._summary([50.0] * 100)
        self.assertEqual(summary["verdict"], "60/90 works")

    def test_too_many_timeouts_fails(self):
        """20 of 120 slow requests cut off: under 90% recovered."""
        summary = self._summary([50.0] * 100, timeouts=20)
        self.assertEqual(summary["verdict"], "60/90 does not meet the thresholds")


if __name__ == "__main__":
    unittest.main()

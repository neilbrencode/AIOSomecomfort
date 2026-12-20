"""Tests for analyze_timing.py against a synthetic log with known answers."""

import contextlib
import datetime as dt
import io
import json
import pathlib
import re
import sys
import tempfile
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
        lines += [
            # Headers, then the body read timed out: a cut-off timeout.
            _lib(1200, f"{REQ} -> 200 application/json TimeoutError after 60.3 s"),
            _update(1200.05, "climate update: TimeoutError, relogin no, 60.4 s"),
            # Another integration's late update: not counted.
            _line(
                1250,
                "homeassistant.components.climate",
                "Updating other climate took longer than the scheduled update"
                " interval 0:00:30",
                level="WARNING",
            ),
        ]
        # 445 s after the last live update: a gap over 6 minutes.
        lines += _poll(1400, 0.5)
        history = [
            {"state": "heat", "last_changed": _at(0)},
            {"state": "unavailable", "last_changed": _at(1000)},
            {"state": "heat", "last_changed": _at(1100)},
        ]
        self.summary = analyze_timing.summarize(analyze_timing.parse(lines, history))

    def test_denominator_includes_timeouts_and_starts_at_30_1(self):
        """30.1, 45.0, 45.1, 60.0, 60.1 and both timeouts: 7, not 30.0."""
        self.assertEqual(
            self.summary["denominator (30.1 s or more, timeouts included)"], 7
        )

    def test_usable_recovery_needs_a_live_update(self):
        """By 45 s: 30.1 and 45.0. By 60 s: those plus 45.1 and 60.0."""
        self.assertEqual(self.summary["recovered by 45 s, usable"], 2)
        self.assertEqual(self.summary["recovered by 60 s, usable"], 4)
        self.assertEqual(self.summary["recovered by 60 s, transport"], 5)

    def test_cut_off_and_other_failures(self):
        """Both timeouts, with or without headers, are cut off; the 500 isn't."""
        self.assertEqual(self.summary["cut off at 60 s"], 2)
        self.assertEqual(self.summary["other request failures"], 1)

    def test_startup_and_relogin_requests_are_not_polling(self):
        """The saved-list start's request and the re-login's two are not polling."""
        self.assertEqual(self.summary["startup or stage requests"], 3)
        self.assertEqual(self.summary["updates with a re-login"], 1)
        self.assertEqual(self.summary["polling requests"], 11)

    def test_gaps_warnings_and_availability(self):
        """One honeywell late warning (not the other's), one gap, one period."""
        self.assertEqual(
            self.summary["late-update warnings (skipped polls, inferred)"], 1
        )
        self.assertEqual(self.summary["gaps over 6 minutes"], 1)
        self.assertEqual(self.summary["unavailable periods"], 1)

    def test_too_few_slow_requests_is_inconclusive(self):
        """7 slow requests is under the 100-request minimum."""
        self.assertTrue(self.summary["verdict"].startswith("inconclusive"))


class TestMatching(unittest.TestCase):
    """An update matches exactly one request, or none."""

    def test_two_requests_near_one_update_match_neither(self):
        """Two polling requests within 0.2 s of a live update: no usable credit."""
        lines = [
            _lib(100.0, f"{REQ} -> 200 application/json, 40.0 s"),
            _lib(100.1, f"{REQ} -> 200 application/json, 40.0 s"),
            _update(100.15, "climate update: live, relogin no, 40.2 s"),
        ]
        summary = analyze_timing.summarize(analyze_timing.parse(lines))
        self.assertEqual(summary["updates without a single matched request"], 1)
        self.assertEqual(summary["recovered by 60 s, usable"], 0)
        self.assertEqual(summary["recovered by 60 s, transport"], 2)


class TestVerdict(unittest.TestCase):
    """Each threshold on its own, with every other one passing."""

    def _summary(
        self, slow=40.0, fast=0, no_live=0, timeouts=0, gap=False, history=None
    ):
        lines, t = [], 100.0
        for _ in range(100):
            lines += _poll(t, slow)
            t += 90
        for _ in range(fast):
            lines += _poll(t, 0.5)
            t += 90
        for _ in range(no_live):
            lines += _poll(t, 0.5, outcome="no live data")
            t += 90
        for _ in range(timeouts):
            lines += [
                _lib(t, f"{REQ} -> TimeoutError after 60.2 s"),
                _update(t + 0.05, "climate update: TimeoutError, relogin no, 60.3 s"),
            ]
            t += 90
        if gap:
            t += 400  # one gap over 6 minutes between live replies
            lines += _poll(t, 0.5)
        if history is None:
            history = [{"state": "heat", "last_changed": _at(0)}]
        return analyze_timing.summarize(analyze_timing.parse(lines, history))

    def test_works_with_all_replies_usable_by_45_s(self):
        """100 slow requests, all usable by 45 s, all live: works; 45 s share 1.0."""
        summary = self._summary()
        self.assertEqual(summary["verdict"], "60/90 works")
        self.assertEqual(summary["usable recovery by 45 s, share of denominator"], 1.0)

    def test_works_with_replies_after_45_s(self):
        """Usable by 60 s but after 45 s: works; 45 s share 0.0, not judged."""
        summary = self._summary(slow=50.0)
        self.assertEqual(summary["verdict"], "60/90 works")
        self.assertEqual(summary["usable recovery by 45 s, share of denominator"], 0.0)

    def test_recovery_under_90_percent_fails(self):
        """12 timeouts of 112 slow: 89% recovered, live share still 97%."""
        summary = self._summary(slow=50.0, fast=300, timeouts=12)
        self.assertEqual(
            summary["verdict"],
            "60/90 does not meet the thresholds: usable recovery by 60 s",
        )

    def test_live_share_under_95_percent_fails(self):
        """All slow requests recovered, but 10 of 110 updates had no live data."""
        summary = self._summary(no_live=10)
        self.assertEqual(
            summary["verdict"], "60/90 does not meet the thresholds: live share"
        )

    def test_a_gap_over_6_minutes_fails(self):
        """Everything else passes; one 400 s gap between usable replies."""
        summary = self._summary(gap=True)
        self.assertEqual(
            summary["verdict"],
            "60/90 does not meet the thresholds: gaps between usable replies",
        )

    def test_an_unavailable_period_fails(self):
        """Everything else passes; the recorded history has one unavailable period."""
        history = [
            {"state": "heat", "last_changed": _at(0)},
            {"state": "unavailable", "last_changed": _at(500)},
            {"state": "heat", "last_changed": _at(600)},
        ]
        summary = self._summary(history=history)
        self.assertEqual(
            summary["verdict"], "60/90 does not meet the thresholds: availability"
        )

    def test_no_history_gives_no_verdict(self):
        """Without availability history, the result can't be judged."""
        lines = []
        for i in range(100):
            lines += _poll(100 + 90 * i, 40.0)
        summary = analyze_timing.summarize(analyze_timing.parse(lines))
        self.assertTrue(summary["verdict"].startswith("incomplete"))

    def test_no_update_lines_gives_no_verdict(self):
        """Request lines but no climate update lines: usable recovery is unknown."""
        lines = [
            _lib(100 + 90 * i, f"{REQ} -> 200 application/json, 40.0 s")
            for i in range(100)
        ]
        history = [{"state": "heat", "last_changed": _at(0)}]
        summary = analyze_timing.summarize(analyze_timing.parse(lines, history))
        self.assertTrue(summary["verdict"].startswith("incomplete"))
        self.assertIn("no climate update lines", summary["verdict"])

    def test_a_history_starting_after_the_lines_gives_no_verdict(self):
        """Yesterday's or a later export doesn't cover this run."""
        lines = []
        for i in range(100):
            lines += _poll(100 + 90 * i, 40.0)
        history = [{"state": "heat", "last_changed": _at(50_000)}]
        summary = analyze_timing.summarize(analyze_timing.parse(lines, history))
        self.assertTrue(summary["verdict"].startswith("incomplete"))
        self.assertIn("history starts after", summary["verdict"])

    def test_rest_history_times_with_a_zone_work(self):
        """REST history gives zone-aware UTC times; they're compared as local."""
        lines = []
        for i in range(100):
            lines += _poll(100 + 90 * i, 40.0)
        utc = (T0 - dt.timedelta(hours=1)).astimezone(dt.UTC)
        history = [{"state": "heat", "last_changed": utc.isoformat()}]
        summary = analyze_timing.summarize(analyze_timing.parse(lines, history))
        self.assertEqual(summary["verdict"], "60/90 works")

    def test_missing_update_lines_count_as_not_live(self):
        """94 matched live updates and 6 requests with no update line: 94%."""
        lines = []
        for i in range(100):
            if i < 94:
                lines += _poll(100 + 90 * i, 40.0)
            else:
                lines.append(
                    _lib(100 + 90 * i, f"{REQ} -> 200 application/json, 40.0 s")
                )
        history = [{"state": "heat", "last_changed": _at(0)}]
        summary = analyze_timing.summarize(analyze_timing.parse(lines, history))
        self.assertEqual(
            summary["polling requests without an update line (counted as not live)"], 6
        )
        self.assertEqual(
            summary["verdict"],
            # Usable recovery is 94%, above 90%; only live share (94%) fails.
            "60/90 does not meet the thresholds: live share",
        )

    def test_only_outages_in_the_window_count(self):
        """An outage that ended before the first line doesn't count; one spanning it does."""
        lines = []
        for i in range(100):
            lines += _poll(10_000 + 90 * i, 40.0)
        before = [
            {"state": "heat", "last_changed": _at(0)},
            {"state": "unavailable", "last_changed": _at(1000)},
            {"state": "heat", "last_changed": _at(2000)},
        ]
        summary = analyze_timing.summarize(analyze_timing.parse(lines, before))
        self.assertEqual(summary["unavailable periods"], 0)
        self.assertEqual(summary["verdict"], "60/90 works")
        spanning = [
            {"state": "heat", "last_changed": _at(0)},
            {"state": "unavailable", "last_changed": _at(9_000)},
            {"state": "heat", "last_changed": _at(10_050)},
        ]
        summary = analyze_timing.summarize(analyze_timing.parse(lines, spanning))
        self.assertEqual(summary["unavailable periods"], 1)

    def test_an_empty_history_gives_no_verdict(self):
        """An empty export (wrong entity, nothing recorded) is no evidence."""
        lines = []
        for i in range(100):
            lines += _poll(100 + 90 * i, 40.0)
        summary = analyze_timing.summarize(analyze_timing.parse(lines, []))
        self.assertTrue(summary["verdict"].startswith("incomplete"))

    def test_more_than_one_thermostat_gives_no_verdict(self):
        """A discovery line showing two thermostats: they can't be told apart."""
        lines = [
            _lib(
                10, "discover: ok, 1 locations, 2 devices, 0 skipped, 6 requests, 3.0 s"
            )
        ]
        for i in range(100):
            lines += _poll(100 + 90 * i, 40.0)
        history = [{"state": "heat", "last_changed": _at(0)}]
        summary = analyze_timing.summarize(analyze_timing.parse(lines, history))
        self.assertTrue(summary["verdict"].startswith("not supported"))

    def test_log_times_with_a_zone_offset_work(self):
        """Home Assistant 2026.12 writes "16:26:47.534-08:00": those lines count."""
        request = (
            "2026-12-19 16:31:40.373-08:00 DEBUG (MainThread) [somecomfort.timing]"
            " GET /portal/Device/CheckDataSession/{id} -> 200 application/json, 0.5 s"
        )
        update = (
            "2026-12-19 16:31:40.374-08:00 DEBUG (MainThread)"
            " [custom_components.honeywell.timing] climate update: live, relogin no, 0.5 s"
        )
        live = (request, update)
        report = analyze_timing.parse(live)
        self.assertEqual(len(report.requests), 1)
        self.assertEqual(len(report.updates), 1)
        self.assertIs(report.updates[0].request, report.requests[0])
        # A full window written with offsets reaches the same verdict.
        lines = [
            _with_offset(line) for i in range(100) for line in _poll(100 + 90 * i, 40.0)
        ]
        history = [{"state": "heat", "last_changed": _at(0)}]
        summary = analyze_timing.summarize(analyze_timing.parse(lines, history))
        self.assertEqual(
            summary["denominator (30.1 s or more, timeouts included)"], 100
        )
        self.assertEqual(summary["verdict"], "60/90 works")

    def test_no_slow_requests_is_not_a_recovery_failure(self):
        """With nothing over 30 s, recovery isn't judged, and the verdict waits."""
        lines = [line for i in range(10) for line in _poll(100 + 90 * i, 0.5)]
        history = [{"state": "heat", "last_changed": _at(0)}]
        summary = analyze_timing.summarize(analyze_timing.parse(lines, history))
        self.assertTrue(summary["checks"]["usable recovery by 60 s"].startswith("n/a"))
        self.assertTrue(summary["verdict"].startswith("inconclusive"))

    def test_no_timing_lines_is_an_error(self):
        """A file with no line the parser recognises fails; it's no measurement."""
        code, _, err = _run_main(["2026-12-19T16:26:47 not a Home Assistant line"])
        self.assertEqual(code, 1)
        self.assertIn("no request lines parsed", err)


class TestCommandLine(unittest.TestCase):
    """Several files, the input check, and the old calling form."""

    def test_files_in_any_order_with_an_overlap_count_once(self):
        lines = [line for i in range(20) for line in _poll(100 + 90 * i, 40.0)]
        whole = _run_main(lines)
        # Rotated copies, newest first, overlapping by four lines.
        split = _run_main(lines[16:], lines[:20])
        self.assertEqual(whole[0], 0)
        self.assertEqual(split[1], whole[1])
        self.assertIn("denominator (30.1 s or more, timeouts included): 20", whole[1])

    def test_runs_come_out_in_order_from_files_given_newest_first(self):
        lines = []
        for run, start in enumerate((0, 1000, 2000, 3000)):
            lines.append(_update(start, "timing file: started"))
            lines += [
                line for i in range(3) for line in _poll(start + 100 + 90 * i, 0.5)
            ]
            lines.append(_update(start + 500, "timing file: stopped"))
        whole = _run_main(lines)
        # One file per run, as rotated copies would be, newest first.
        split = _run_main(lines[24:], lines[16:24], lines[8:16], lines[:8])
        runs = [line for line in whole[1].splitlines() if line.startswith("runs")]
        self.assertEqual(whole[0], 0)
        starts = re.findall(r"'started': '([^']*)'", runs[0])
        self.assertEqual(starts, [_shown(0), _shown(1000), _shown(2000), _shown(3000)])
        self.assertEqual(
            [line for line in split[1].splitlines() if line.startswith("runs")], runs
        )

    def test_request_only_update_only_and_marker_only_inputs_fail(self):
        polls = [line for i in range(5) for line in _poll(100 + 90 * i, 0.5)]
        requests = [line for line in polls if "somecomfort.timing" in line]
        updates = [line for line in polls if "honeywell.timing" in line]
        markers = [
            _update(0, "timing file: started"),
            _update(999, "timing file: stopped"),
        ]
        for lines, missing in (
            (requests + markers, "climate update"),
            (updates + markers, "request"),
            (markers, "request"),
        ):
            code, _, err = _run_main(lines)
            self.assertEqual(code, 1, missing)
            self.assertIn(f"no {missing} lines parsed", err)

    def test_the_old_history_argument_is_refused(self):
        lines = [line for i in range(5) for line in _poll(100 + 90 * i, 0.5)]
        history = ['[{"state": "heat", "last_changed": "2026-12-19T08:00:00"}]']
        code, _, err = _run_main(lines, history)
        self.assertEqual(code, 1)
        self.assertIn("pass it with --history", err)

    def test_history_from_the_command_line_is_used(self):
        lines = [line for i in range(5) for line in _poll(100 + 90 * i, 0.5)]
        without = _run_main(lines)
        with_history = _run_main(
            lines, history=[{"state": "heat", "last_changed": _at(0)}]
        )
        self.assertIn(
            "'availability': 'unknown: no availability history given'", without[1]
        )
        self.assertEqual(with_history[0], 0)
        self.assertIn("'availability': 'pass'", with_history[1])

    def test_a_gap_across_a_clock_change_is_its_real_length(self):
        """Spring forward: 01:59:30-08:00 to 03:01:00-07:00 is 90 s, not an hour."""
        lines = []
        for stamp in (
            "2026-03-08 01:58:00.000-08:00",
            "2026-03-08 01:59:30.000-08:00",
            "2026-03-08 03:01:00.000-07:00",
            "2026-03-08 03:02:30.000-07:00",
        ):
            lines += _live_poll_at(stamp)
        summary = analyze_timing.summarize(analyze_timing.parse(lines))
        self.assertEqual(summary["longest gap between usable replies (s)"], 90.0)
        self.assertEqual(summary["gaps over 6 minutes"], 0)
        self.assertEqual(summary["updates without a single matched request"], 0)

    def test_history_across_a_fall_back_change_is_read_in_time_order(self):
        """01:55-07:00 comes before 01:05-08:00: the outage ended before the lines."""
        stamps = [f"2026-11-01 01:{15 + 2 * i:02d}:00.000-08:00" for i in range(3)]
        lines = []
        for stamp in stamps:
            lines += _live_poll_at(stamp)
        history = [
            {"state": "heat", "last_changed": "2026-11-01T01:00:00-07:00"},
            {"state": "unavailable", "last_changed": "2026-11-01T01:55:00-07:00"},
            {"state": "heat", "last_changed": "2026-11-01T01:05:00-08:00"},
        ]
        summary = analyze_timing.summarize(analyze_timing.parse(lines, history))
        self.assertEqual(summary["unavailable periods"], 0)
        self.assertEqual(summary["checks"]["availability"], "pass")

    def test_a_log_with_unrelated_json_lines_is_still_a_log(self):
        # First in the file, so the history check reads it and finds no JSON.
        lines = ["[1, 2", '{"not": "history"}']
        lines += [line for i in range(5) for line in _poll(100 + 90 * i, 0.5)]
        code, out, _ = _run_main(lines)
        self.assertEqual(code, 0)
        self.assertIn("polling requests: 5", out)


class TestRuns(unittest.TestCase):
    """Timing file markers show runs; the fixed rules still judge the gaps."""

    def setUp(self):
        lines = [_update(0, "timing file: started")]
        lines += [line for i in range(5) for line in _poll(100 + 90 * i, 40.0)]
        lines += [_update(600, "timing file: stopped")]
        # Home Assistant restarts; the first live update is 380 s after the
        # previous one.
        lines += [_update(700, "timing file: started")]
        lines += [line for i in range(5) for line in _poll(840 + 90 * i, 0.5)]
        # A second, unmarked gap of 400 s: no restart inside it.
        lines += [line for line in _poll(1600, 0.5)]
        history = [{"state": "heat", "last_changed": _at(0)}]
        self.summary = analyze_timing.summarize(analyze_timing.parse(lines, history))

    def test_records_after_a_stop_are_not_that_runs(self):
        """A plain log's updates after a clean stop don't count for the run."""
        lines = [_update(0, "timing file: started")]
        lines += [line for i in range(3) for line in _poll(100 + 90 * i, 40.0)]
        lines += [_update(500, "timing file: stopped")]
        lines += [line for i in range(4) for line in _poll(3600 + 90 * i, 40.0)]
        summary = analyze_timing.summarize(analyze_timing.parse(lines))
        (run,) = summary["runs (from timing file markers)"]
        self.assertEqual(run["updates"], 3)
        self.assertEqual(run["live updates"], 3)
        self.assertEqual(run["requests over 30 s"], 3)

    def test_runs_are_listed(self):
        runs = self.summary["runs (from timing file markers)"]
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0]["stopped"], _shown(600))
        self.assertEqual(runs[0]["requests over 30 s"], 5)
        self.assertEqual(runs[1]["stopped"], "no stop marker")
        self.assertEqual(runs[1]["live updates"], 6)
        self.assertAlmostEqual(runs[1]["first live after start (s)"], 140.0, delta=0.11)

    def test_gaps_are_listed_with_whether_they_span_a_restart(self):
        listed = self.summary["gaps over 6 minutes, listed"]
        self.assertEqual([spans for _, _, spans in listed], [True, False])

    def test_the_fixed_gap_rule_still_counts_a_restart_gap(self):
        """The rule isn't changed: a restart gap fails it; the reader decides."""
        self.assertEqual(self.summary["gaps over 6 minutes"], 2)
        self.assertEqual(self.summary["checks"]["gaps between usable replies"], "fail")

    def test_markers_dont_move_the_collected_interval(self):
        """The window runs from the first measurement, not the start marker."""
        first, last = self.summary["collected"]
        self.assertEqual(first, _shown(100))
        self.assertEqual(last, _shown(1600.05))

    def test_a_start_marker_before_the_history_doesnt_hide_availability(self):
        lines = [_update(0, "timing file: started")]
        lines += [line for i in range(5) for line in _poll(120 + 90 * i, 0.5)]
        history = [{"state": "heat", "last_changed": _at(60)}]
        summary = analyze_timing.summarize(analyze_timing.parse(lines, history))
        self.assertEqual(summary["checks"]["availability"], "pass")


def _live_poll_at(stamp: str) -> list[str]:
    """A live poll's request and update lines at a written time, offset included."""
    request = (
        f"{stamp} DEBUG (MainThread) [somecomfort.timing] {REQ}"
        " -> 200 application/json, 0.5 s"
    )
    update = (
        f"{stamp} DEBUG (MainThread) [custom_components.honeywell.timing]"
        " climate update: live, relogin no, 0.5 s"
    )
    return [request, update]


def _shown(seconds: float) -> str:
    """How the summary prints the time `seconds` after T0."""
    return analyze_timing._show((T0 + dt.timedelta(seconds=seconds)).astimezone())


def _run_main(*files, history=None):
    """Run the command line on files of lines; return (code, stdout, stderr)."""
    with tempfile.TemporaryDirectory() as folder:
        paths = []
        if history is not None:
            path = pathlib.Path(folder, "history.json")
            path.write_text(json.dumps(history), encoding="utf-8")
            paths += ["--history", str(path)]
        for i, lines in enumerate(files):
            path = pathlib.Path(folder, f"log{i}.txt")
            path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
            paths.append(str(path))
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = analyze_timing.main(["analyze_timing.py", *paths])
    return code, out.getvalue(), err.getvalue()


def _with_offset(line: str) -> str:
    """The same line with this machine's zone offset after its time."""
    stamp = line[:23]
    aware = dt.datetime.fromisoformat(stamp).astimezone()
    return aware.isoformat(sep=" ", timespec="milliseconds") + line[23:]


if __name__ == "__main__":
    unittest.main()

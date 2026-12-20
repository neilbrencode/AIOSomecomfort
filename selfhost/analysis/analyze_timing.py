"""Analyse build D's timing lines against the thresholds in fork issue #5's plan.

Input: Home Assistant log lines (only these are used):

- ``[somecomfort.timing]`` request and stage lines;
- ``[custom_components.honeywell.timing]`` climate update lines;
- the late-update warning, "Updating honeywell climate took longer than the
  scheduled update interval".

Usage: ``analyze_timing.py [--history states.json] LOG [LOG ...]``. LOG is
Home Assistant's log or build D.1's timing file (``honeywell-timing.log``
and its rotated copies), in any order: lines from all files are merged in
time order and exact duplicates kept once. The run fails (exit 1) unless
both request lines and climate update lines parse.

Build D.1's file also has ``timing file: started`` and ``timing file:
stopped`` markers at each Home Assistant start and stop. They are used only
to list runs and to flag a gap that spans a restart, for the reader: the
checks still use the rules below, so a restart gap over 6 minutes fails the
gap check, and the reader decides whether it counts.

Optionally (``--history``), a JSON file of recorded states for ``climate.downstairs_2``: a
list of ``{"state": ..., "last_changed": ISO time}``, from the REST history
API, states and times only.

Rules, as the plan fixes them:

- Requests are ``CheckDataSession`` lines. One inside a stage's time window
  (a login, discover or check stage, from its summary's end time minus its
  elapsed time) belongs to that stage, not to polling, and so does one inside
  a re-login update's window.
- Each ``climate update`` line with ``relogin no`` is matched to the single
  polling request that ended within 0.2 s of it. Re-login updates, and
  updates with no single match, are counted apart and kept out of the
  recovery figures.
- On the printed one-decimal values: over 30 s means 30.1 or more;
  recovered by 45 s means a success at 45.0 or under; by 60 s, 60.0 or
  under; a success printed above 60.0 (rounding) counts as by 60 s; a
  timeout is always cut off.
- The denominator is every polling request at 30.1 s or more, timeouts
  included. It is used for both the 100-request stopping rule and the
  percentages.
- Usable recovery needs the matched update to be ``live``; transport
  recovery needs only a 200. A request that got headers and then raised
  (``200 application/json TimeoutError after ...``) counts as that exception.
- Late-update warnings count only for the honeywell climate platform.
- One thermostat only: the lines can't tell thermostats apart, so a
  discovery line showing more than one gives no verdict.
- Each threshold is a check (pass, fail or unknown). Missing climate update
  lines, missing history, or a history that starts after the timing lines
  make a check unknown, and the verdict incomplete.
- 45 s is not judged: the share of slow replies usable by 45 s is shown, but
  choosing 45 s needs its own run at 45 s.

Known limits; read the numbers, don't only trust the verdict:

- The history export must cover the whole log window. A history that stops
  early looks the same as an unchanged state, and can't be detected.
- An update is matched to the request that ends within 0.2 s of it. A
  refresh that also fetches ``GetData`` (humidifier or dehumidifier
  thermostats) ends later and goes unmatched, which understates recovery
  and live share. On a thermostat without them, ``GetData`` runs only at
  discovery.
- The verdict is a summary of fixed rules, not a substitute for looking at
  the request and update counts it prints.
"""

from __future__ import annotations

import argparse
import bisect
import datetime as dt
import itertools
import json
import re
import sys
from dataclasses import dataclass, field

LINE = re.compile(
    # Home Assistant 2026.12 writes the zone offset after the time:
    # "2026-12-19 16:26:47.534-08:00 DEBUG (MainThread) [logger] message".
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+(?:[+-]\d\d:\d\d)?) \w+ \([^)]*\) "
    r"\[([^\]]+)\] (.*)$"
)
REQUEST = re.compile(
    r"GET /portal/Device/CheckDataSession/\{id\} -> "
    r"(?:(\d{3}) [^,]+(?:, \d+ entries)?, (\d+\.\d) s|(\w+) after (\d+\.\d) s|"
    r"(\d{3}) \S+ (\w+) after (\d+\.\d) s)$"
)
STAGE = re.compile(
    r"^(login|discover|discover \(saved list\)|check locations): (\w+),.* (\d+\.\d) s$"
)
UPDATE = re.compile(r"^climate update: (.+), relogin (yes|no), (\d+\.\d) s$")
# Written by build D.1's timing file when Home Assistant starts and stops.
MARKER = re.compile(r"^timing file: (started|stopped)$")
LATE = "Updating honeywell climate took longer than the scheduled update interval"
DEVICES = re.compile(
    r"^discover(?: \(saved list\))?: \w+, \d+ locations, (\d+) devices,"
)
MATCH_WINDOW = 0.2
MAX_GAP = 360.0


def _time(text: str) -> dt.datetime:
    """A zone-aware time, so elapsed times are right across a clock change.

    Times that carry a zone (REST history times, and log lines from Home
    Assistant 2026.12) keep it. Times without one (older log lines) are taken
    as this machine's local time, which must be the Home Assistant instance's
    zone.
    """
    when = dt.datetime.fromisoformat(text)
    return when if when.tzinfo is not None else when.astimezone()


def _show(when: dt.datetime | None) -> str | None:
    """A time for the printed summary, in this machine's local time."""
    if when is None:
        return None
    return when.astimezone().isoformat(sep=" ", timespec="milliseconds")


@dataclass
class Request:
    end: dt.datetime
    seconds: float
    outcome: str  # "200", a status such as "401", or an exception type
    stage: str | None = None


@dataclass
class Update:
    end: dt.datetime
    seconds: float
    outcome: str
    relogin: bool
    request: Request | None = None


@dataclass
class Report:
    requests: list[Request] = field(default_factory=list)
    updates: list[Update] = field(default_factory=list)
    stages: list[tuple[dt.datetime, str, str, float]] = field(default_factory=list)
    late: int = 0
    unavailable: list[tuple[dt.datetime, dt.datetime | None]] = field(
        default_factory=list
    )
    have_history: bool = False
    history_start: dt.datetime | None = None
    first_line: dt.datetime | None = None
    last_line: dt.datetime | None = None
    max_devices: int = 0
    markers: list[tuple[dt.datetime, str]] = field(default_factory=list)


def parse(lines, history=None) -> Report:
    report = Report()
    for raw in lines:
        m = LINE.match(raw.rstrip("\n"))
        if not m:
            continue
        when, logger, message = _time(m.group(1)), m.group(2), m.group(3)

        def seen(when=when):
            """A timing line that parsed: it widens the collected interval."""
            if report.first_line is None or when < report.first_line:
                report.first_line = when
            if report.last_line is None or when > report.last_line:
                report.last_line = when

        if LATE in message:
            report.late += 1
        elif logger == "somecomfort.timing":
            r = REQUEST.search(message)
            if r:
                seen()
                if r.group(1):
                    report.requests.append(Request(when, float(r.group(2)), r.group(1)))
                elif r.group(3):
                    report.requests.append(Request(when, float(r.group(4)), r.group(3)))
                else:
                    # Headers arrived, then the exception (e.g. a body read
                    # that timed out): the outcome is the exception.
                    report.requests.append(Request(when, float(r.group(7)), r.group(6)))
                continue
            s = STAGE.match(message)
            if s:
                seen()
                report.stages.append((when, s.group(1), s.group(2), float(s.group(3))))
            d = DEVICES.match(message)
            if d:
                report.max_devices = max(report.max_devices, int(d.group(1)))
        elif logger.endswith("honeywell.timing"):
            u = UPDATE.match(message)
            k = MARKER.match(message)
            if k:
                # Not seen(): markers list runs, and never move the window a
                # judged rule (availability) is checked against.
                report.markers.append((when, k.group(1)))
            if u:
                seen()
                report.updates.append(
                    Update(when, float(u.group(3)), u.group(1), u.group(2) == "yes")
                )
    report.requests.sort(key=lambda r: r.end)
    ends = [r.end for r in report.requests]

    def between(start, end):
        """The requests that ended from start to end, inclusive."""
        lo = bisect.bisect_left(ends, start)
        hi = bisect.bisect_right(ends, end)
        return report.requests[lo:hi]

    for end, name, _, seconds in report.stages:
        for request in between(end - dt.timedelta(seconds=seconds), end):
            if request.stage is None:
                request.stage = name
    for update in report.updates:
        if update.relogin:
            # Every request in a re-login update (its login and its second
            # refresh) belongs to the re-login, not to polling.
            start = update.end - dt.timedelta(seconds=update.seconds)
            for request in between(start, update.end):
                if request.stage is None:
                    request.stage = "relogin"
    window = dt.timedelta(seconds=MATCH_WINDOW)
    for update in report.updates:
        if update.relogin:
            continue
        candidates = [
            r
            for r in between(update.end - window, update.end + window)
            if r.stage is None
        ]
        if len(candidates) == 1:
            update.request = candidates[0]
    if history:  # an empty export is no evidence of availability
        report.have_history = True
        report.history_start = min(_time(h["last_changed"]) for h in history)
        down = None
        for state in sorted(history, key=lambda s: _time(s["last_changed"])):
            when = _time(state["last_changed"])
            if state["state"] == "unavailable" and down is None:
                down = when
            elif state["state"] != "unavailable" and down is not None:
                report.unavailable.append((down, when))
                down = None
        if down is not None:
            report.unavailable.append((down, None))
        # Only periods overlapping the timing lines' window count.
        if report.first_line is not None and report.last_line is not None:
            report.unavailable = [
                (start, end)
                for start, end in report.unavailable
                if start <= report.last_line
                and (end is None or end >= report.first_line)
            ]
    return report


def summarize(report: Report) -> dict:
    polling = [r for r in report.requests if r.stage is None]
    denominator = [r for r in polling if r.seconds >= 30.1]
    live_requests = {
        id(u.request) for u in report.updates if u.request and u.outcome == "live"
    }

    def recovered(limit: float, usable: bool) -> int:
        return sum(
            1
            for r in denominator
            if r.outcome == "200"
            and (r.seconds <= limit or limit == 60.0)
            and (not usable or id(r) in live_requests)
        )

    cut_off = sum(1 for r in denominator if r.outcome == "TimeoutError")
    other = sum(1 for r in polling if r.outcome not in ("200", "TimeoutError"))
    n = len(denominator)
    live_times = sorted(u.end for u in report.updates if u.outcome == "live")
    gaps = [(b - a).total_seconds() for a, b in itertools.pairwise(live_times)]
    outcomes: dict[str, int] = {}
    for u in report.updates:
        outcomes[u.outcome] = outcomes.get(u.outcome, 0) + 1
    matched = {id(u.request) for u in report.updates if u.request}
    # A polling request without its own update line: its update line is
    # missing, so it counts as a non-live update (conservative).
    unmatched_requests = sum(1 for r in polling if id(r) not in matched)
    updates_counted = len(report.updates) + unmatched_requests
    live_share = outcomes.get("live", 0) / updates_counted if updates_counted else 0.0
    usable_45, usable_60 = recovered(45.0, True), recovered(60.0, True)
    summary = {
        "polling requests": len(polling),
        "polling requests under 30 s": len(polling) - n,
        "denominator (30.1 s or more, timeouts included)": n,
        "recovered by 45 s, usable": usable_45,
        "recovered by 60 s, usable": usable_60,
        "recovered by 45 s, transport": recovered(45.0, False),
        "recovered by 60 s, transport": recovered(60.0, False),
        "cut off at 60 s": cut_off,
        "other request failures": other,
        "startup or stage requests": len(report.requests) - len(polling),
        "updates by outcome": outcomes,
        "updates with a re-login": sum(1 for u in report.updates if u.relogin),
        "polling requests without an update line (counted as not live)": (
            unmatched_requests
        ),
        "updates without a single matched request": sum(
            1 for u in report.updates if not u.relogin and u.request is None
        ),
        "late-update warnings (skipped polls, inferred)": report.late,
        "longest gap between usable replies (s)": max(gaps, default=0.0),
        "gaps over 6 minutes": sum(1 for g in gaps if g > MAX_GAP),
        "unavailable periods": len(report.unavailable),
        "stages": [
            (name, outcome, seconds) for _, name, outcome, seconds in report.stages
        ],
        "collected": (_show(report.first_line), _show(report.last_line)),
        # For reading, not judged: the checks below use the fixed rules.
        "gaps over 6 minutes, listed": [
            (_show(a), round((b - a).total_seconds(), 1), _spans_restart(report, a, b))
            for a, b in itertools.pairwise(live_times)
            if (b - a).total_seconds() > MAX_GAP
        ],
        "runs (from timing file markers)": _runs(report, live_times, denominator),
    }
    # Each threshold is a check: pass, fail, or unknown when its evidence is
    # missing. Any unknown makes the verdict incomplete, never a pass or fail.
    checks: dict[str, str] = {}
    if not report.updates:
        checks["usable recovery by 60 s"] = (
            "unknown: no climate update lines (is custom_components.honeywell.timing"
            " at debug?)"
        )
        checks["live share"] = checks["usable recovery by 60 s"]
        checks["gaps between usable replies"] = checks["usable recovery by 60 s"]
    else:
        if not n:
            # Nothing to judge; the 100-request rule makes the verdict
            # inconclusive.
            checks["usable recovery by 60 s"] = "n/a: no request took 30.1 s or more"
        else:
            checks["usable recovery by 60 s"] = (
                "pass" if usable_60 >= 0.9 * n else "fail"
            )
        checks["live share"] = "pass" if live_share >= 0.95 else "fail"
        checks["gaps between usable replies"] = (
            "pass" if summary["gaps over 6 minutes"] == 0 else "fail"
        )
    if not report.have_history:
        checks["availability"] = "unknown: no availability history given"
    elif report.first_line is not None and report.history_start > report.first_line:
        checks["availability"] = "unknown: the history starts after the timing lines do"
    else:
        checks["availability"] = "fail" if report.unavailable else "pass"
    summary["checks"] = checks
    summary["assumes"] = (
        "the history covers the whole log window; one thermostat without"
        " humidity equipment (GetData only at discovery)"
    )
    # Shown for interest only: judging 45 s would mean re-checking live share
    # and gaps without the 45-60 s replies, so it needs its own run at 45 s.
    summary["usable recovery by 45 s, share of denominator"] = (
        round(usable_45 / n, 3) if n else None
    )
    if report.max_devices > 1:
        verdict = (
            "not supported: more than one thermostat; the timing lines can't tell"
            " them apart"
        )
    elif any(v.startswith("unknown") for v in checks.values()):
        verdict = "incomplete: " + "; ".join(
            f"{k} {v}" for k, v in checks.items() if v.startswith("unknown")
        )
    elif n < 100:
        verdict = "inconclusive: fewer than 100 requests took 30.1 s or more"
    elif all(v == "pass" for v in checks.values()):
        verdict = "60/90 works"
    else:
        verdict = "60/90 does not meet the thresholds: " + ", ".join(
            k for k, v in checks.items() if v == "fail"
        )
    summary["verdict"] = verdict
    return summary


def _spans_restart(report: Report, start: dt.datetime, end: dt.datetime) -> bool:
    """Whether a Home Assistant start (a timing file marker) lies in a gap."""
    return any(
        start < when < end and kind == "started" for when, kind in report.markers
    )


def _runs(report: Report, live_times: list, denominator: list) -> list[dict]:
    """One entry per Home Assistant run the timing file marked, for reading.

    Not judged: a run's figures only show where a gap, a missing stop marker
    or a run with no updates is, for the reader to look at.
    """
    starts = [when for when, kind in report.markers if kind == "started"]
    runs = []
    for i, start in enumerate(starts):
        end = (
            starts[i + 1]
            if i + 1 < len(starts)
            else dt.datetime.max.replace(tzinfo=dt.UTC)
        )
        stops = [w for w, k in report.markers if k == "stopped" and start < w < end]
        if stops:
            end = stops[0]  # what follows a clean stop isn't this run's
        live = [t for t in live_times if start <= t <= end]
        runs.append(
            {
                "started": _show(start),
                "stopped": _show(stops[0]) if stops else "no stop marker",
                "updates": sum(1 for u in report.updates if start <= u.end <= end),
                "live updates": len(live),
                "requests over 30 s": sum(
                    1 for r in denominator if start <= r.end <= end
                ),
                "first live after start (s)": (
                    round((live[0] - start).total_seconds(), 1) if live else None
                ),
            }
        )
    return runs


def read_lines(paths: list[str]) -> list[str]:
    """Home Assistant log lines from every file, merged in time order.

    Exact duplicate lines (an overlapping copy) are kept once; lines that
    aren't Home Assistant log lines are dropped.
    """
    seen = set()
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.rstrip("\n")
                if LINE.match(line):
                    seen.add(line)
    return sorted(seen, key=lambda line: _time(LINE.match(line).group(1)))


def _is_history(path: str) -> bool:
    """A history export passed as a log, as the old command line did."""
    with open(path, encoding="utf-8", errors="replace") as f:
        first = f.read(1)
        while first.isspace():
            first = f.read(1)
        if first != "[":  # a log line starts with its date
            return False
        text = first + f.read()
    try:
        return isinstance(json.loads(text), list)
    except ValueError:
        return False


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="analyze_timing.py",
        description="Analyse build D's timing lines (fork issue #5).",
    )
    parser.add_argument("--history", help="recorded states, a JSON list")
    parser.add_argument("logs", nargs="+", metavar="LOG", help="log files, any order")
    args = parser.parse_args(argv[1:])
    for path in args.logs:
        if _is_history(path):
            print(
                f"error: {path} is a history export; pass it with --history",
                file=sys.stderr,
            )
            return 1
    history = None
    if args.history:
        with open(args.history, encoding="utf-8") as f:
            history = json.load(f)
    report = parse(read_lines(args.logs), history)
    if not report.requests or not report.updates:
        # Both streams are needed: requests alone make every poll look
        # non-live, and updates alone leave no denominator. A wrong file, an
        # unrecognised line format or a logger left off is never a result.
        missing = "request" if not report.requests else "climate update"
        print(f"error: no {missing} lines parsed from {args.logs}", file=sys.stderr)
        return 1
    for key, value in summarize(report).items():
        print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

"""What `qk admissions log` and `qk admissions usage` say of synthetic logs and capacity readings (vocaro/queuekeeper#628).

The expected text is what the reporting functions printed before they moved to queuekeeper.admission_reporting.
Every calculation runs with locks, processes, threads and sockets refused."""
import contextlib
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 - private host state
from queuekeeper import admission_reporting, lane_timing, offload_host, placement, remote, resources

BASE = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
UNTIL = BASE + timedelta(minutes=180)
# A refusal's kinds with their blockers and a cause of no backfill, and one an older toolkit wrote without them.
WAIT = {"refusals": {"slots": 3, "wholeHost": 1}, "first": "slots", "load": {"max": 8.5}, "busy": {"max": 91.0},
        "blockers": {"ordinaryAhead": 3, "wholeHostAhead": 1}, "backfillRefusals": {"tooLittleHistory": 2}}
OLDER_WAIT = {"refusals": {"exclusive": 2}, "first": "exclusive", "load": {"max": None}}


def line(minute, event, identity, label="Alpha gate", **more):
    record = {"time": (BASE + timedelta(minutes=minute)).isoformat(), "event": event, "identity": identity,
              "pid": 7, "kind": "heavy", "label": label}
    if event in ("admitted", "withdrawn"): record.setdefault("waited", 0)
    record.update(more)
    if event == "ended": record.setdefault("held", 60)
    if event in ("ended", "withdrawn"): record.setdefault("outcome", "released")
    return record


LOG = [
    line(-190, "ended", "cut", held=900),                    # an end alone: admitted before the log
    line(0, "admitted", "first"),                            # on the period's start, an older toolkit's line
    line(10, "ended", "first", held=600),
    line(20, "withdrawn", "timed", "Beta suite", waited=30, outcome="timed-out", holders=2, load=3.5, busy=50.0,
         wait=WAIT),
    line(45, "withdrawn", "stopped", "Gamma lane", waited=700, outcome="stopped", holders=1, load=None, busy=None,
         wait=OLDER_WAIT),
    line(50, "admitted", "unended", waited=12, wholeHost=True, holders=0, load=1.0, busy=10.0,
         placement={"offered": False, "because": "--here"}),
    line(60, "admitted", "recovered", "swift build", placement={"offered": True, "because": "worker is busy (CPU 97%)"}),
    line(65, "recovered", "recovered", "swift build"),
    line(180, "admitted", "after"),                          # on the period's end
]
IDLE = {"slots": 3, "slotsMax": 9, "busy": [], "load": 1.0, "cpuBusy": 5.0, "busyLimit": 75.0, "wholeHost": [],
        "exclusive": [], "kept": None, "queuedExclusive": None, "memory": 1}
BUSY = {**IDLE, "busy": [1, 0, 2, 3], "cpuBusy": 97.0, "memory": 4,
        "takes": {"wholeHost": False, "foreground": True}, "labels": ["m4"], "settingsFile": "/x.json"}

SUMMARY = [
    "heavy: 3 admitted, 2 withdrawn (timed-out 1, stopped 1); waited mean 2m28s, max 11m40s; waited behind "
    "exclusive 1 (11m40s), slots 1 (22s), wholeHost 1 (8s), unrecorded 2 (0s); load when asked mean 2.2, max "
    "3.5, while waiting max 8.5; CPU busy when asked mean 30%, max 50%, while waiting max 91%; held mean "
    "10m00s, max 10m00s, total 10m00s; ends released 1, unlogged 1, recovered 1",
    "  Alpha gate: 2 admitted; waited mean 6s, max 12s; waited behind unrecorded 1 (0s); load when asked mean "
    "1.0, max 1.0; CPU busy when asked mean 10%, max 10%; held mean 10m00s, max 10m00s, total 10m00s; ends "
    "released 1, unlogged 1",
    "  Beta suite: 0 admitted, 1 withdrawn (timed-out 1); waited mean 30s, max 30s; waited behind slots 1 "
    "(22s), wholeHost 1 (8s); load when asked mean 3.5, max 3.5, while waiting max 8.5; CPU busy when asked "
    "mean 50%, max 50%, while waiting max 91%",
    "  Gamma lane: 0 admitted, 1 withdrawn (stopped 1); waited mean 11m40s, max 11m40s; waited behind "
    "exclusive 1 (11m40s)",
    "  swift build: 1 admitted; waited mean 0s, max 0s; ends recovered 1",
]
BREAKDOWN = [
    "whole-host: 1 admitted; waited mean 12s, max 12s; load when asked mean 1.0, max 1.0; CPU busy when asked "
    "mean 10%, max 10%; ends unlogged 1; admitted waits p50 12s, p95 12s, max 12s",
    "  Alpha gate: 1 admitted; waited mean 12s, max 12s; load when asked mean 1.0, max 1.0; CPU busy when "
    "asked mean 10%, max 10%; ends unlogged 1; admitted waits p50 12s, p95 12s, max 12s",
    "one-slot: 2 admitted; waited mean 0s, max 0s; held mean 10m00s, max 10m00s, total 10m00s; ends released "
    "1, recovered 1; admitted waits p50 0s, p95 0s, max 0s",
    "scope unrecorded: 0 admitted, 2 withdrawn (stopped 1, timed-out 1); waited mean 6m05s, max 11m40s; waited "
    "behind exclusive work (queued or running) 1 (11m40s), one-slot work queued ahead 1 (22s), whole-host work "
    "queued ahead 1 (8s); load when asked mean 3.5, max 3.5, while waiting max 8.5; CPU busy when asked mean "
    "50%, max 50%, while waiting max 91%; refused backfill by too few passing runs of its lane to know its "
    "usual time 1 (8s); detailed blockers for 1 of 2 requests with refusals",
]
USAGE = [
    "Capacity now:",
    "                   this Mac (Here) | worker | gone",
    "  slots busy       0 of 3 guaranteed, 9 at most | 4 of 3 guaranteed, 9 at most (slots 0, 1, 2, 3) | "
    "unavailable: ssh failed",
    "  CPU busy         5% (limit 75%) | 97% (limit 75%) | -",
    "  memory           normal | critical | -",
    "  whole-host       none | none | -",
    "  exclusive        none | none | -",
    "  queued ahead     none | none | -",
    "  heavy lane       spare capacity | worker is busy (CPU 97% busy, at or above its HEAVY_BUSY_LIMIT=75%) "
    "and admitted work runs there, so it takes no more | -",
    "  whole-host lane  spare capacity | worker takes no whole-host gates, by its settings (/x.json) | -",
    "  takes            unknown: its toolkit does not report its settings | exclusive work, model runs, "
    "foreground work; not whole-host gates (all by default) | -",
    "  labels           unknown | m4 | -",
    "  settings         - | /x.json | -",
    "Foreground lanes go to: worker; unknown whether gone or this Mac takes them, whose settings could not be "
    "read",
    "Admitted heavy jobs from 2026-12-01 12:00 UTC to 2026-12-01 15:00 UTC (time at N heavy jobs at once):",
    "  this Mac (Here): 3 admitted; time at N heavy jobs: 0 22%, 1 75%, 2 3%; mean 0.8; a whole-host lane held "
    "it 72%",
    "  worker: 0 admitted; time at N heavy jobs: 0 100%; mean 0.0; a whole-host lane held it 0%",
    "  gone: log unavailable: log timed out",
    "Why this Mac's admissions made in the period ran here:",
    "  never offered to another Mac: 1, held 2h10m",
    "    qk run --here: 1, held 2h10m",
    "  offered to another Mac and declined: 1, held 5m00s",
    "    worker is busy (CPU N%): 1, held 5m00s",
    "  placement unrecorded (an older toolkit's line, or a caller's own admission, such as qk admit's before "
    "it logged placement): 1, held 10m00s",
    "    a lane: 1, held 10m00s",
    "      Alpha gate: held 10m00s",
    "  Light lanes take no admission and are not logged: each runs where it starts, never offered.",
]


def refused(*_args, **_kwargs):
    raise AssertionError("a report's calculation must not lock, start a process or thread, or open a socket")


@contextlib.contextmanager
def calculating():
    with patch.object(fcntl, "flock", refused), patch.object(subprocess, "Popen", refused), \
         patch.object(os, "posix_spawn", refused), patch.object(socket, "socket", refused), \
         patch.object(threading.Thread, "start", refused):
        yield


class Reports(unittest.TestCase):
    def setUp(self):
        zone = patch.dict(os.environ, {"TZ": "UTC"})
        zone.start()
        self.addCleanup(time.tzset)
        self.addCleanup(zone.stop)
        time.tzset()
        self.entries = [resources.read_entry(json.dumps(each)) for each in LOG]
        self.rules = admission_reporting.CapacityRules(remote.spare, remote.settings_reading, offload_host.KINDS,
                                                       resources.PRESSURE, placement.MOST_HEADROOM)

    def summary(self, **options):
        with calculating():
            return admission_reporting.summarize(self.entries, BASE, UNTIL, percentile=lane_timing.percentile,
                                                 **options)

    def test_summaries_at_the_periods_edges_with_withdrawn_unended_and_older_lines(self):
        self.assertEqual(self.summary(), SUMMARY)
        self.assertEqual(self.summary(wait_breakdown=True), BREAKDOWN)

    def test_usage_with_busy_unread_and_unavailable_macs(self):
        here = ("this Mac (Here)", "this Mac", IDLE, self.entries)
        there = [("worker", "worker", BUSY, []), ("gone", "gone", "ssh failed", "log timed out")]
        with calculating():
            lines = list(admission_reporting.usage_lines(here, there, BASE, UNTIL, rules=self.rules,
                                                         now=UNTIL + timedelta(hours=1)))
        self.assertEqual(lines, USAGE)

    def test_resources_prints_the_same_report_and_usage(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "log"
            log.write_text("".join(json.dumps(each) + "\n" for each in LOG) + "not json\n")
            out = []
            self.assertEqual(resources.report([log], BASE, UNTIL, out.append), 0)
        self.assertEqual(out, [
            f"Admission log {log}, from 2026-12-01 08:50 UTC to 2026-12-01 15:00 UTC.",
            "Requests made from 2026-12-01 12:00 UTC until 2026-12-01 15:00 UTC:", *SUMMARY,
            "1 line(s) could not be read."])
        out = []
        here = ("this Mac (Here)", "this Mac", IDLE, self.entries)
        there = [("worker", "worker", BUSY, []), ("gone", "gone", "ssh failed", "log timed out")]
        self.assertEqual(resources.usage(here, there, BASE, UNTIL, out.append), 0)
        self.assertEqual(out, USAGE)

    def test_resources_keeps_its_names_and_patches_of_them_take_effect(self):
        for name in resources._REPORTED:
            self.assertIs(getattr(resources, name), getattr(admission_reporting, name), name)
        self.assertEqual(resources.duration(3725), "1h02m")
        with self.assertRaises(AttributeError): resources.no_such_name
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "log"
            log.write_text(json.dumps(LOG[1]) + "\n")
            out = []
            with patch.object(resources, "summarize", return_value=["patched"]):
                resources.report([log], out=out.append)
        self.assertEqual(out[-1], "patched")
        with patch.object(remote, "spare", return_value="patched verdict"):
            self.assertIn("patched verdict", "\n".join(resources.capacity_lines([("m", "m", IDLE)])))
        self.assertEqual(resources.summarize(self.entries, BASE, UNTIL), SUMMARY)


if __name__ == "__main__":
    unittest.main()

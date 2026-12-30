"""Admission deadlines and the expected end of work that holds a slot."""
import contextlib
from datetime import datetime, timezone
from io import StringIO
import json
import os
import re
from pathlib import Path
import sys
import time
from unittest.mock import patch

import host_isolation  # noqa: F401 -- protect host services before test imports
from queuekeeper import cli, lane_timing, resources
from test_support.admission import AdmissionCase


class DeadlineTests(AdmissionCase):
    def wait_behind(self, holder, waiter_timeout, **options):
        """Wait waiter_timeout seconds behind holder, held in this process as exclusive or whole-host work with options:
        the holder's guard entry, the TimeoutError that ended the wait, what the wait printed and how long it took."""
        os.environ["HEAVY_SETTLE_SECONDS"] = "0"
        printed = StringIO()
        with contextlib.redirect_stderr(StringIO()), resources.Admission(holder, timeout=0, **options) as held:
            entry = json.loads(held.guard.read_text())["owners"][held.identity]
            with patch.dict(os.environ), contextlib.redirect_stderr(printed):
                os.environ.pop(resources.TOKEN)
                began = time.monotonic()
                with self.assertRaises(TimeoutError) as ended:
                    with resources.Admission("ExampleLibrary check", timeout=waiter_timeout): self.fail("admitted beside it")
                took = time.monotonic() - began
        return entry, ended.exception, printed.getvalue(), took

    def test_a_holder_whose_stated_limit_ends_after_the_deadline_is_said_at_once_and_the_wait_goes_on(self):
        """vocaro/queuekeeper#255: an exclusive or whole-host holder admitted with a time limit of its own that ends
        after a waiter's deadline (2026-11-27: 8,100 s against 5,400 s) is named at once, with when its limit ends, the
        waiter's deadline and how to outlast it, once; the waiter still waits out its whole deadline."""
        for kind in ({"exclusive": True}, {"whole_host": True}):
            with self.subTest(**kind):
                entry, error, printed, took = self.wait_behind("ExampleProject bench", 0.3, limit=8100, **kind)
                ends = datetime.fromisoformat(entry["limitEndsAt"])
                self.assertAlmostEqual((ends - datetime.now(timezone.utc)).total_seconds(), 8100, delta=30)
                late = [line for line in printed.splitlines() if "time limit" in line]
                self.assertEqual(len(late), 1, printed)
                self.assertIn(f"heavy: ExampleProject bench holds the host with a time limit that ends at {entry['limitEndsAt']}, "
                              "after this wait's deadline, ", late[0])
                self.assertIn("It waits to its deadline all the same", late[0])
                self.assertIn("It has held the host for", late[0])
                self.assertIn("No comparable passing timing is available.", late[0])
                outlast = int(re.search(r"--timeout (\d+)", late[0]).group(1))
                self.assertAlmostEqual(outlast, 8100 + 60, delta=30)
                self.assertIn("or run the work on another Mac", late[0])
                # Said before the first five-minute report would have been due, and the wait was not shortened.
                self.assertLess(printed.index("time limit"), printed.index("heavy: waiting"))
                self.assertGreaterEqual(took, 0.3)
                self.assertIn(f"ExampleProject bench's time limit ends at {entry['limitEndsAt']}, after this wait's deadline; "
                              f"a wait of {outlast}s outlasts it", str(error))
                self.assertIn("nothing ran", str(error))

    def test_the_deadline_warning_uses_the_blocking_lanes_own_passing_history(self):
        for time_, seconds in enumerate((720, 780, 840, 900, 960), start=30):
            lane_timing.record("ExampleProject", "gate", seconds, at=time_)
        lane_timing.record("ExampleProject", "gate", 4000, at=20)
        lane_timing.record("ExampleLibrary", "gate", 4000, at=40)
        holder = {"project": "ExampleProject", "lane": "gate", "staleSince": 25}
        with patch.dict(os.environ, {lane_timing.STALE_VARIABLE: '{"*": 50}'}):
            _, error, printed, took = self.wait_behind("ExampleProject gate", 0.2, limit=8100,
                                                      whole_host=True, timing_lane=holder)
        self.assertIn("gate: usually 14m–16m over 5 passing runs on that Mac", printed)
        # Judged by the lane's usual time, not by the 8,100 s limit (#469).
        self.assertIn("ExampleProject gate usually holds the host until about ", printed)
        self.assertIn("Its time limit, which ends at ", printed)
        self.assertIn("is only the worst case", printed)
        self.assertNotIn("may hold the host until then", printed)
        outlast = int(re.search(r"--timeout (\d+)", printed).group(1))
        self.assertAlmostEqual(outlast, 960 + 60, delta=30)
        self.assertGreaterEqual(took, 0.2)
        self.assertIn("ExampleProject gate usually holds the host until about ", str(error))
        self.assertIn("nothing ran", str(error))

    def record_gate_runs(self, seconds):
        for time_ in range(30, 35): lane_timing.record("ExampleProject", "gate", seconds, at=time_)

    def test_a_holder_whose_usual_time_ends_before_the_deadline_is_not_warned_of_for_its_longer_limit(self):
        """vocaro/queuekeeper#469: a gate that usually takes a quarter of an hour, with a three-hour limit, said it might
        hold the host for hours. With enough passing runs the usual time judges, and one that ends in time says nothing."""
        self.record_gate_runs(3)
        holder = {"project": "ExampleProject", "lane": "gate"}
        _, error, printed, took = self.wait_behind("ExampleProject gate", 4, limit=10800, whole_host=True, timing_lane=holder)
        self.assertNotIn("time limit", printed)
        self.assertNotIn("usually holds", printed)
        self.assertNotIn("time limit", str(error))
        self.assertIn("nothing ran", str(error))
        self.assertGreaterEqual(took, 4)

    def test_a_holder_that_has_outrun_its_usual_time_is_judged_by_its_limit_and_says_so(self):
        self.record_gate_runs(0.0001)
        holder = {"project": "ExampleProject", "lane": "gate"}
        _, error, printed, _ = self.wait_behind("ExampleProject gate", 0.3, limit=10800, whole_host=True, timing_lane=holder)
        self.assertIn("holds the host with a time limit that ends at", printed)
        self.assertIn("which it has already outrun, so only its time limit bounds it", printed)
        self.assertIn("time limit ends at", str(error))

    def test_a_holder_whose_limit_ends_in_time_or_that_states_none_waits_as_before(self):
        """vocaro/queuekeeper#255: a holder whose stated limit ends before the waiter's deadline, or that states no limit
        of its own, adds nothing to the wait's words."""
        for name, options in [("limit within the deadline", {"limit": 0.5}), ("no limit", {})]:
            with self.subTest(name):
                entry, error, printed, took = self.wait_behind("ExampleProject bench", 2, exclusive=True, **options)
                self.assertEqual("limitEndsAt" in entry, "limit" in options)
                self.assertNotIn("time limit", printed)
                self.assertNotIn("time limit", str(error))
                self.assertIn("it waits behind exclusive work holding the host: ExampleProject bench", str(error))
                self.assertGreaterEqual(took, 2)


class LaneLimitTests(AdmissionCase):
    def test_a_lane_that_sets_its_timeout_records_when_that_limit_ends_and_one_on_the_default_does_not(self):
        """vocaro/queuekeeper#255: a whole-host lane's own timeout is a stated limit, which its guard entry records for
        whoever waits behind it, as qk admit --time-limit does; the 2-hour default states none."""
        root = Path(self.temp.name)
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        probe = [sys.executable, "-c", f"import pathlib; print('guard', pathlib.Path({str(guard)!r}).read_text())"]
        (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Limits", "lanes": {
            "timed": {"command": probe, "resource": "heavy", "wholeHost": True, "timeout": 8100},
            "untimed": {"command": probe, "resource": "heavy", "wholeHost": True}}}))
        os.environ["HEAVY_SETTLE_SECONDS"] = "0"
        for lane, limit, extra in [("timed", 8100, []), ("untimed", None, []), ("timed", 8100, ["--", "filter"])]:
            with self.subTest(lane), patch.object(cli, "refresh_policy", return_value="policy"), \
                    patch.object(cli, "source_identity", return_value={}), \
                    patch.dict(os.environ, {lane_timing.STALE_VARIABLE: '{"*": 25, "timed": 20}'}), \
                    contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
                self.assertEqual(cli.main(["--project", str(root), "run", lane, *extra]), 0)
                printed = (root / f".build/queuekeeper/{lane}/run.log").read_text()
                owners = json.loads(printed.split("guard ", 1)[1].splitlines()[0])["owners"]
                [entry] = [owner for owner in owners.values() if owner.get("wholeHost")]
                if limit is None:
                    self.assertNotIn("limitEndsAt", entry)
                else:
                    ends = datetime.fromisoformat(entry["limitEndsAt"])
                    self.assertAlmostEqual((ends - datetime.now(timezone.utc)).total_seconds(), limit, delta=60)
                if limit is not None and not extra:
                    self.assertEqual(entry["timingLane"], {"project": "Limits", "lane": "timed", "staleSince": 25})
                else:
                    self.assertNotIn("timingLane", entry)

    def test_a_one_slot_lane_that_sets_its_timeout_records_its_timing_lane_so_it_can_backfill_and_be_expected(self):
        """vocaro/queuekeeper#540: only a whole-host lane carried a timing lane, so no one-slot lane could backfill beside a
        waiting whole-host lane (#533) and no holder's end could be estimated."""
        root = Path(self.temp.name)
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        probe = [sys.executable, "-c", f"import pathlib; print('guard', pathlib.Path({str(guard)!r}).read_text())"]
        (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "OneSlot", "lanes": {
            "timed": {"command": probe, "resource": "heavy", "timeout": 600},
            "untimed": {"command": probe, "resource": "heavy"}}}))
        os.environ["HEAVY_SETTLE_SECONDS"] = "0"
        for lane, extra, recorded in [("timed", [], True), ("untimed", [], False), ("timed", ["--", "filter"], False)]:
            with self.subTest(lane, extra=extra), patch.object(cli, "refresh_policy", return_value="policy"), \
                    patch.object(cli, "source_identity", return_value={}), \
                    patch.dict(os.environ, {lane_timing.STALE_VARIABLE: '{"*": 25, "timed": 20}'}), \
                    contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
                self.assertEqual(cli.main(["--project", str(root), "run", lane, *extra]), 0)
                printed = (root / f".build/queuekeeper/{lane}/run.log").read_text()
                owners = json.loads(printed.split("guard ", 1)[1].splitlines()[0])["owners"]
                [entry] = [owner for owner in owners.values() if owner.get("label", "").endswith(lane)]
                self.assertFalse(entry.get("wholeHost"))
                if recorded:
                    self.assertEqual(entry["timingLane"], {"project": "OneSlot", "lane": "timed", "staleSince": 25})
                else:
                    self.assertNotIn("timingLane", entry)

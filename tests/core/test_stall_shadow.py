"""The paused reading of quiet (vocaro/queuekeeper#596), which the monitor records beside its own and never acts on."""
import contextlib
from io import StringIO
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

import host_isolation
from queuekeeper import progress, stall_shadow


class Lane:
    """A monitor of two processes, sampled at chosen moments, with readings and a log that the test changes."""
    def __init__(self, test, directory, seconds=60, supervisors=None):
        self.log = Path(directory) / "run.log"
        self.log.touch()
        self.monitor = progress.Monitor({"seconds": seconds, "action": "stop"}, self.log, None)
        self.monitor.live_paths = []
        self.readings, self.supervisors, self.said = {1: ("born", 0.0), 2: ("born", 0.0)}, supervisors, []
        for patcher in (patch.object(progress, "cpu", side_effect=lambda ids, **_: self.readings),
                        patch.object(progress, "process_name", return_value="work")):
            patcher.start()
            test.addCleanup(patcher.stop)

    def look(self, *moments, slept=0):
        for moment in moments:
            with patch.object(progress.time, "monotonic", return_value=moment), \
                    patch.object(progress.time, "time", return_value=1000 + moment + slept), \
                    contextlib.redirect_stderr(StringIO()):
                self.said.append(self.monitor.observe({1: "born", 2: "born"}, supervisors=self.supervisors))
        return self.monitor.last["quietSeconds"], self.record()

    def record(self):
        return json.loads(self.monitor.status.read_text())["pausedQuiet"]


class PausedQuietTests(unittest.TestCase):
    def lane(self, **options):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Lane(self, directory.name, **options)

    def test_without_a_gap_it_is_the_monitors_own_quiet(self):
        lane = self.lane()
        today, record = lane.look(*range(41))
        self.assertEqual((today, record["quietSeconds"], record["resumedGaps"], record["reached"]), (40, 40, 0, 0))
        lane.log.write_text("output")
        today, record = lane.look(41, 42)
        self.assertEqual((today, record["quietSeconds"], record["maximumQuietSeconds"]), (1, 1, 40))

    def test_a_gap_that_ends_as_it_began_is_not_counted_and_loses_nothing(self):
        # A late sample, then a sample that cannot be read.
        for unread in (False, True):
            with self.subTest(unread=unread):
                lane = self.lane()
                lane.look(*range(41))
                if unread:
                    lane.readings, kept = None, lane.readings
                    lane.look(41)
                    lane.readings = kept
                today, record = lane.look(100)
                self.assertIn(today, (0, None))
                self.assertEqual((record["quietSeconds"], record["resumedGaps"]), (40, 1))

    def test_it_reaches_the_bound_where_the_monitor_does_not_and_says_whether_the_lane_went_on(self):
        lane = self.lane()
        lane.look(*range(41))
        _today, record = lane.look(*range(100, 119))
        # 40 s before the gap and 18 after it, with less than the 30 s unbroken that the bound asks for.
        self.assertEqual((record["quietSeconds"], record["reached"]), (58, 0))
        today, record = lane.look(*range(119, 131))
        # The monitor counts from the first sample after the one that found the gap.
        self.assertEqual((today, record["quietSeconds"], record["reached"]), (29, 70, 1))
        self.assertEqual((record["firstReachedAt"], record["firstReachedAfterSeconds"] is not None,
                          record["todayQuietSecondsAtFirstReach"], record["progressedAfterReachAt"]),
                         (1130, True, 29, None))
        self.assertFalse(any(lane.said), "the paused reading stops nothing")
        lane.log.write_text("output")
        _today, record = lane.look(131)
        self.assertEqual((record["quietSeconds"], record["progressedAfterReachAt"], record["reached"]), (0, 1131, 1))

    def test_anything_that_differs_after_a_gap_starts_it_again(self):
        def logged(lane): lane.log.write_text("output")
        def worked(lane): lane.readings = {**lane.readings, 2: ("born", .01)}
        def born(lane): lane.readings = {**lane.readings, 3: ("born", 0.0)}
        def gone(lane): lane.readings = {1: ("born", 0.0)}
        def reused(lane): lane.readings = {**lane.readings, 2: ("later", 0.0)}
        for change in (logged, worked, born, gone, reused):
            with self.subTest(change.__name__):
                lane = self.lane()
                lane.look(*range(41))
                change(lane)
                _today, record = lane.look(100)
                self.assertEqual((record["quietSeconds"], record["maximumQuietSeconds"], record["resumedGaps"]),
                                 (0, 40, 0))

    def test_sleep_a_clock_change_and_a_very_long_gap_start_it_again(self):
        for what, moment, slept in (("the Mac slept", 45, 600), ("the clock was set back", 45, -100),
                                    ("nothing was seen for over ten minutes", 41 + stall_shadow.LONGEST_GAP, 0)):
            with self.subTest(what):
                lane = self.lane()
                lane.look(*range(41))
                _today, record = lane.look(moment, slept=slept)
                self.assertEqual((record["quietSeconds"], record["resumedGaps"]), (0, 0))

    def test_a_supervisors_polling_is_bridged_and_its_work_is_not_hidden_by_a_long_gap(self):
        # 15% of a core for at most 10 s of the gap: 1.5 s of CPU is let past, however long the gap was.
        for used, bridged in ((.5, True), (1.6, False)):
            with self.subTest(used=used):
                lane = self.lane(supervisors={1: 1})
                lane.look(*range(41))
                lane.readings = {**lane.readings, 1: ("born", used)}
                _today, record = lane.look(100)
                self.assertEqual((record["quietSeconds"], record["resumedGaps"]), (40, 1) if bridged else (0, 0))

    def test_a_fault_in_it_leaves_the_monitor_as_it_was(self):
        for step in ("sample", "record", "restart"):
            with self.subTest(step), patch.object(stall_shadow.Paused, step, side_effect=ZeroDivisionError("shadow")):
                lane = self.lane(seconds=3)
                today, record = lane.look(*range(4))
                self.assertEqual(today, 3)
                self.assertIsNotNone(lane.said[-1])
                self.assertEqual(record, {"error": "ZeroDivisionError: shadow"})
        with patch.object(stall_shadow.Paused, "record", return_value={"unwritable": object()}):
            lane = self.lane(seconds=3)
            today, record = lane.look(*range(4))
            self.assertEqual(today, 3)
            self.assertTrue(record["error"].startswith("TypeError"), record)

    def test_it_is_kept_in_the_record_and_not_in_the_live_copy(self):
        lane = self.lane()
        lane.look(0, 1)
        self.assertNotIn("pausedQuiet", lane.monitor.last)
        lane.monitor.finish("exit-0")
        self.assertEqual(progress.recorded(lane.monitor.status)["pausedQuiet"]["quietSeconds"], 1)


class SummaryTests(unittest.TestCase):
    def test_runs_are_counted_once_and_those_that_differ_are_named(self):
        tool = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/probes/stall-shadow-summary.py"))

        def record(run, observed, state, **paused):
            return {"run": run, "observedAt": observed, "state": state, "lane": run, "pausedQuiet": paused}

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            # A run's record, an earlier copy of it inside a receipt, and files that are not records.
            (folder / "a.progress.json").write_text(json.dumps(record("a", 2, "exit-0", reached=1,
                                                                      progressedAfterReachAt=1)))
            (folder / "receipt.json").write_text(json.dumps({"lanes": {"a": {"stall": record("a", 1, "observing",
                                                                                           reached=0)}},
                                                             "stall": record("b", 1, "Stalled", reached=1)}))
            (folder / "c.progress.json").write_text(json.dumps(record("c", 1, "exit-0", error="broke")))
            (folder / "torn.json").write_text("{")
            lines = tool["summary"](list(tool["kept"]([directory]).values()))
        self.assertEqual(lines[0], "3 runs with a paused reading")
        for expected in ("1  paused reading reached, then the lane made progress", "1  both reached",
                         "1  paused reading failed"):
            self.assertIn(expected, [line.strip() for line in lines])
        self.assertTrue(any(line.startswith("paused reading reached, then the lane made progress: run a ")
                            for line in lines), lines)


if __name__ == "__main__":
    unittest.main()

"""How wide a lane really is, measured over its process tree, and the feedback on its declared width (vocaro/queuekeeper#494)."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 - keeps the tests off the real host

from queuekeeper import lane_timing, lane_width


def history(tmp):
    return patch.dict(os.environ, {"HEAVY_SLOT_DIR": tmp, lane_timing.STALE_VARIABLE: ""})


def run(avg=2.0, peak=3.0, memory=1 << 30, wall=120.0, host=30.0, cpus=10):
    return {"wallSeconds": wall, "avgCores": avg, "peakCores": peak, "maxCores": peak + 1, "peakMemoryBytes": memory,
            "samples": 100, "cpus": cpus, "peakMethod": lane_width.PEAK_METHOD, "hostBusyMean": host, "hostBusyMax": host + 10}


class MeterTests(unittest.TestCase):
    def test_it_measures_the_cores_and_memory_of_the_tree_its_process_runs(self):
        spin = "import time\nend = time.time() + 2.5\nwhile time.time() < end: pass"
        with patch.object(lane_width, "MIN_WALL", 1), patch.object(lane_width, "HOST_SECONDS", 0.5):
            with lane_width.Meter(sample=0.25) as meter:
                workers = [subprocess.Popen([sys.executable, "-c", spin]) for _ in range(2)]
                for worker in workers: worker.wait()
            found = meter.summary()
        self.assertIsNotNone(found)
        # Two processes spun for 2.5 s: well over one core on average, and not more than the two of them.
        self.assertGreater(found["avgCores"], 1.0)
        self.assertLess(found["avgCores"], 2.5)
        self.assertGreater(found["peakCores"], 1.0)
        self.assertGreater(found["peakMemoryBytes"], 1 << 20)

    def test_processes_that_start_and_end_between_samples_count_in_the_samples(self):
        # Each child uses 0.2 s of CPU and lives well under the sample interval, started by a parent that waits for it,
        # as a test worker starts its subprocesses. Read from running processes alone, the samples held a fraction of
        # this (vocaro/queuekeeper#638).
        child = "import time\nwhile time.process_time() < 0.2: pass"
        parent = ("import subprocess, sys, time\nend = time.monotonic() + 6\n"
                  "while time.monotonic() < end: subprocess.run([sys.executable, '-c', sys.argv[1]])")
        with patch.object(lane_width, "MIN_WALL", 1):
            with lane_width.Meter(sample=1.0) as meter:
                workers = [subprocess.Popen([sys.executable, "-c", parent, child]) for _ in range(2)]
                for worker in workers: worker.wait()
            found = meter.summary()
        sampled = sum(meter.cores) / len(meter.cores)
        # The samples cover all but the run's last part of a second, so their mean is near the average, on any load.
        self.assertGreater(sampled, 0.7 * found["avgCores"])
        self.assertLess(sampled, 1.3 * found["avgCores"])
        self.assertGreater(found["peakCores"], 0.7 * found["avgCores"])

    def test_a_run_shorter_than_the_least_that_measures_says_nothing(self):
        with lane_width.Meter(sample=0.1) as meter: time.sleep(0.3)
        self.assertIsNone(meter.summary())


class CountingTests(unittest.TestCase):
    def test_a_run_beside_other_work_is_kept_but_not_counted(self):
        self.assertEqual(lane_width.counted(run(avg=2.0, host=30.0)), (True, None))
        count, why = lane_width.counted(run(avg=2.0, host=60.0))
        self.assertFalse(count)
        self.assertIn("other work used about 40% of the Mac", why)
        found = run()
        del found["hostBusyMean"], found["hostBusyMax"]
        self.assertEqual(lane_width.counted(found), (True, None), "a run with no reading of the Mac counts")

    def test_the_declaration_is_read_against_the_macs_guaranteed_slots(self):
        self.assertEqual(lane_width.declared({"wholeHost": True}, 3), {"kind": "whole-host", "slots": 3, "asked": None})
        self.assertEqual(lane_width.declared({"width": 2}, 3), {"kind": "wide", "slots": 2, "asked": 2})
        self.assertEqual(lane_width.declared({"width": 5}, 3), {"kind": "whole-host", "slots": 3, "asked": 5})
        self.assertEqual(lane_width.declared({}, 3), {"kind": "one-slot", "slots": 1, "asked": 1})


class AdviceTests(unittest.TestCase):
    def record(self, lane="gate", count=6, **kwargs):
        declaration = {"kind": "wide", "slots": 8, "asked": 8}
        for index in range(count):
            lane_width.record("P", lane, run(**kwargs), declaration, at=100 + index)

    def test_it_suggests_the_width_that_covers_the_highest_peak_of_the_last_counted_runs(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            self.record(count=4, peak=5.4)
            self.assertIsNone(lane_width.advice("P", "gate", slots=8), "fewer than FEWEST counted runs")
            self.record(count=1, avg=2.9, peak=5.4)
            found = lane_width.advice("P", "gate", slots=8, memory=64 << 30)
            self.assertEqual((found["width"], found["limit"], found["samples"]), (6, "CPU", 5))
            self.assertAlmostEqual(found["avg"], 2.18)
            self.assertEqual(lane_width.line("P", "gate", {"kind": "wide", "slots": 8, "asked": 8}, 8).split(": ", 1)[0],
                             "queuekeeper width")

    def test_runs_on_a_busy_mac_and_runs_before_a_stale_mark_do_not_count(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            self.record(count=5, peak=2.0)
            self.record(count=5, peak=9.0, host=70.0)
            self.assertEqual(lane_width.advice("P", "gate", slots=8)["width"], 2)
            lane_timing.mark_stale("P", ["gate"], "the lane changed", at=1000)
            self.assertIsNone(lane_width.advice("P", "gate", slots=8))

    def test_only_the_newest_runs_count(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            self.record(count=10, peak=9.0)
            for index in range(lane_width.RECENT):
                lane_width.record("P", "gate", run(peak=2.0), {"kind": "wide", "slots": 8, "asked": 8}, at=500 + index)
            self.assertEqual(lane_width.advice("P", "gate", slots=8)["width"], 2)

    def test_the_suggested_width_is_never_below_the_reported_average(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            self.record(count=lane_width.FEWEST, avg=6.1, peak=3.5, cpus=18)
            found = lane_width.advice("P", "gate", slots=8)
            self.assertEqual((found["width"], found["cpuWidth"]), (7, 7))

    def test_a_record_sampled_before_ended_processes_counted_suggests_nothing(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            old = {key: value for key, value in run().items() if key != "peakMethod"}
            for index in range(lane_width.RECENT):
                lane_width.record("P", "gate", old, {"kind": "wide", "slots": 8, "asked": 8}, at=200 + index)
            self.assertIsNone(lane_width.advice("P", "gate", slots=8))
            self.assertEqual(len(lane_timing.read()), lane_width.RECENT, "they stay in the history")

    def test_memory_sets_the_width_when_the_lane_holds_more_than_its_slots_share(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            self.record(count=5, peak=2.0, memory=40 << 30)
            found = lane_width.advice("P", "gate", slots=8, memory=64 << 30)
            self.assertEqual((found["width"], found["limit"], found["cpuWidth"]), (5, "memory", 2))
            said = lane_width.words(found, {"kind": "wide", "slots": 8, "asked": 8})
            self.assertIn("declared 8, used 2.0 avg / 2.0 p95 over the last 5 runs; width 5 would do", said)
            self.assertIn("memory (40.0 GB at most) sets it, not the CPU", said)

    def test_the_line_says_what_would_do_in_place_of_whole_host(self):
        found = {"samples": 10, "avg": 2.9, "peak": 5.4, "width": 6, "limit": "CPU", "peakMemoryBytes": 1 << 30,
                 "memoryWidth": 1, "cpuWidth": 6}
        self.assertEqual(lane_width.words(found, {"kind": "wide", "slots": 8, "asked": 8}),
                         "declared 8, used 2.9 avg / 5.4 p95 over the last 10 runs; width 6 would do")
        self.assertEqual(lane_width.words(found, {"kind": "whole-host", "slots": 12, "asked": None}),
                         "declared whole-host (12 slots), used 2.9 avg / 5.4 p95 over the last 10 runs; "
                         'width 6 would do, in place of wholeHost: set "width": 6 on the lane')
        self.assertIn("is about right", lane_width.words(found, {"kind": "wide", "slots": 6, "asked": 6}))

    def test_the_doctor_notes_a_lane_whose_declared_width_is_well_off(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            self.record(lane="wide", count=6, peak=2.0)
            self.record(lane="whole", count=6, peak=1.5)
            self.record(lane="right", count=6, peak=6.5)
            self.record(lane="narrow", count=6, peak=7.0)
            self.record(lane="plain", count=6, peak=1.0)
            lanes = {"wide": {"command": ["x"], "width": 8}, "whole": {"command": ["x"], "wholeHost": True},
                     "right": {"command": ["x"], "width": 7}, "narrow": {"command": ["x"], "width": 3},
                     "plain": {"command": ["x"]}, "self": {"command": ["x"], "resource": "self"}}
            notes = lane_width.notes("P", lanes, 8)
            self.assertEqual([note.split(":")[0] for note in notes], ["narrow", "whole", "wide"])
            self.assertIn("counts as more than it uses", next(note for note in notes if note.startswith("wide")))
            self.assertIn("in place of wholeHost", next(note for note in notes if note.startswith("whole")))
            self.assertIn("overpacked", next(note for note in notes if note.startswith("narrow")))

    def test_width_lines_are_found_in_a_log(self):
        text = f"a\n{lane_width.PREFIX}gate: declared 8\nb\n{lane_width.PREFIX}gate: declared 8\n"
        self.assertEqual(lane_width.found_in(text), [f"{lane_width.PREFIX}gate: declared 8"])


if __name__ == "__main__":
    unittest.main()

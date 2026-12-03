"""A lane stopped part way in a worker's checkout, and the landings after it (vocaro/queuekeeper#438)."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper import merge_queue as mq, stopped_lane
import host_isolation  # noqa: F401

from test_support.queue import Fixture

shard_by = "class"


class StoppedLane(Fixture):
    def worker(self):
        worker = mq.Worker(mq.Queue(self.repo))
        worker.checkout = self.repo
        worker.queue.logs.mkdir(parents=True, exist_ok=True)
        (self.repo / ".gitignore").write_text("out/\n.build/\nlink\n")
        (self.repo / "out").mkdir(exist_ok=True)
        return worker

    def partial(self):
        return self.repo / "out/partial.html"

    def lanes(self, script):
        """processes.run for the gate lane: script(n) is how run n goes, 'stop', 'pass' or 'fail'. A lane fails
        while the half-written file is there, as the tool that reads it back does."""
        runs = []

        def run_lane(command, *, log_path, **_):
            action = script(len(runs)) if callable(script) else script[len(runs)]
            runs.append(action)
            log_path.write_text(f"run {len(runs)}: {action}\n")
            if action == "stop":
                self.partial().write_text("<mml")
                raise mq.processes.Canceled("stopped")
            if action == "fail" or (action == "pass" and self.partial().exists()): return 2
            return 0
        return runs, patch.object(mq.processes, "run", side_effect=run_lane)

    def test_a_failure_after_a_stopped_lane_runs_again_with_what_it_wrote_set_aside(self):
        worker = self.worker()
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: [item.unlink() for item in outside.iterdir()] and outside.rmdir())
        (outside / "target.txt").write_text("kept")
        old = self.repo / "out/old.html"
        old.write_text("whole")
        os.utime(old, (time.time() - 100, time.time() - 100))
        (self.repo / "link").symlink_to(outside)
        runs, patched = self.lanes(["stop", "pass", "pass"])
        with patched:
            self.assertEqual(worker.gate(["gate"], "r1", quick=set())[0], mq.lane_results.UNMEASURED)
            self.assertEqual(len(stopped_lane.stops(self.repo)), 1)
            # What Queuekeeper keeps of its own run stays too, though written while the lane ran.
            own = self.repo / ".build/queuekeeper/gate/results/evidence.txt"
            own.parent.mkdir(parents=True, exist_ok=True)
            own.write_text("evidence")
            os.utime(own, (time.time() + 1, time.time() + 1))
            status, log = worker.gate(["gate"], "r2", quick=set())
        # The second gate's lane failed on the file, and ran again without it.
        self.assertEqual((status, runs), (0, ["stop", "pass", "pass"]))
        self.assertFalse(self.partial().exists())
        aside = list((self.repo / stopped_lane.SET_ASIDE).glob("*/out/partial.html"))
        self.assertEqual([item.read_text() for item in aside], ["<mml"])
        self.assertEqual(old.read_text(), "whole")
        self.assertEqual(own.read_text(), "evidence")
        self.assertEqual((outside / "target.txt").read_text(), "kept")
        self.assertIn("passed", log.read_text())
        self.assertIn("ran again and passed", log.read_text())
        # A whole gate has passed, so nothing is recorded here.
        self.assertEqual(stopped_lane.stops(self.repo), [])

    def test_a_failure_that_the_rerun_repeats_is_returned_with_what_was_stopped_and_set_aside(self):
        worker = self.worker()
        runs, patched = self.lanes(["stop", "fail", "fail"])
        with patched:
            worker.gate(["gate"], "r1", quick=set())
            status, log = worker.gate(["gate"], "r2", quick=set())
        self.assertEqual((status, runs), (2, ["stop", "fail", "fail"]))
        self.assertEqual(worker.failed_lane, "gate")
        self.assertIn("A lane was stopped in this checkout before (gate (stopped", worker.stopped_note)
        self.assertIn("set aside", worker.stopped_note)
        self.assertTrue(worker.stopped_note.endswith("and it failed again"))
        self.assertIn(worker.stopped_note, log.read_text())
        # It stays recorded: no whole gate has passed here.
        self.assertEqual(len(stopped_lane.stops(self.repo)), 1)

    def test_a_failure_with_no_lane_stopped_runs_once_and_says_nothing_of_a_stop(self):
        worker = self.worker()
        self.partial().write_text("<mml")
        runs, patched = self.lanes(["fail", "fail"])
        with patched:
            status, _ = worker.gate(["gate"], "r1", quick=set())
        self.assertEqual((status, runs, worker.stopped_note), (2, ["fail"], ""))
        self.assertTrue(self.partial().exists())

    def test_a_whole_gate_that_passes_clears_the_stop_so_a_later_failure_runs_once(self):
        worker = self.worker()
        runs, patched = self.lanes(["stop", "pass", "fail", "fail"])
        with patched:
            worker.gate(["gate"], "r1", quick=set())
            self.partial().unlink()
            self.assertEqual(worker.gate(["gate"], "r2", quick=set())[0], 0)
            self.assertEqual(stopped_lane.stops(self.repo), [])
            status, _ = worker.gate(["gate"], "r3", quick=set())
        self.assertEqual((status, runs, worker.stopped_note), (2, ["stop", "pass", "fail"], ""))

    def test_a_pass_on_another_mac_or_of_part_of_the_lane_clears_no_stop(self):
        worker = self.worker()
        runs, patched = self.lanes(["stop", "pass", "pass"])
        with patched:
            worker.gate(["gate"], "r1", quick=set())
            self.partial().unlink()
            elsewhere = self.base / "dispatch"
            elsewhere.mkdir()
            (elsewhere / "run.log").write_text("")
            with patch.object(mq.remote, "dispatch", return_value=(elsewhere, "Farm")), \
                    patch.object(worker, "unaltered", return_value=0):
                self.assertEqual(worker.gate(["gate"], "r2", quick=set())[0], 0)
            self.assertEqual(len(stopped_lane.stops(self.repo)), 1)
            self.assertEqual(worker.gate(["gate"], "r3", quick=set(), members={"gate": ["part"]})[0], 0)
        self.assertEqual(len(stopped_lane.stops(self.repo)), 1)

    def test_the_lane_runs_again_on_this_mac(self):
        worker = self.worker()
        runs, patched = self.lanes(["stop", "fail", "pass"])
        with patched as run:
            worker.gate(["gate"], "r1", quick=set())
            worker.gate(["gate"], "r2", quick=set())
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(["--here" in command for command in commands], [False, False, True])

    def test_a_worker_that_ended_while_a_lane_ran_counts_as_a_stop(self):
        worker = self.worker()
        began = time.time() - 10
        stopped_lane.begin(self.repo, "gate", began)
        self.partial().write_text("<mml")
        runs, patched = self.lanes(["pass", "pass"])
        with patched:
            status, log = worker.gate(["gate"], "r1", quick=set())
        self.assertEqual((status, runs), (0, ["pass", "pass"]))
        self.assertIn("the worker ended while it ran", log.read_text())
        self.assertFalse(self.partial().exists())

    def test_a_file_written_after_the_stop_is_not_set_aside(self):
        worker = self.worker()
        runs, patched = self.lanes(["stop", "fail", "fail"])
        with patched:
            worker.gate(["gate"], "r1", quick=set())
            later = self.repo / "out/later.html"
            later.write_text("whole")
            os.utime(later, (time.time() + 60, time.time() + 60))
            worker.gate(["gate"], "r2", quick=set())
        self.assertEqual(later.read_text(), "whole")


if __name__ == "__main__":
    unittest.main()

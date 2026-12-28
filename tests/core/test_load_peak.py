"""What was ready to run when a Mac's load was highest during a lane's command (vocaro/queuekeeper#724)."""
import threading
import unittest
from unittest.mock import Mock, patch

import host_isolation  # noqa: F401 - keeps the tests off the real host
from host_isolation import stretched

from queuekeeper import cli, load_peak

# One simulator booting beside a lane: launchd started both launchd_sim and the lane's qk.
LISTED = {10: (1, "launchd_sim", 1), 11: (10, "maild", 9), 12: (10, "akd", 7), 13: (12, "akd", 2),
          20: (1, "Python", 1), 21: (20, "clang", 3), 22: (20, "sleep", 0), 30: (99, "orphan", None)}


def reading(runnable, load=500.0):
    return {"time": 0, "load": load, "runnable": runnable, "programs": {}, "trees": {}, "unread": 0}


class ReadingTests(unittest.TestCase):
    def test_threads_are_counted_by_program_and_by_the_process_at_the_top_of_each_tree(self):
        found = load_peak.take(496.42, read=lambda: (LISTED, 5), now=lambda: 100.04)
        self.assertEqual((found["time"], found["load"], found["runnable"], found["unread"]), (100.0, 496.4, 23, 5))
        self.assertEqual(found["programs"]["akd"], [2, 9])
        self.assertNotIn("sleep", found["programs"])
        self.assertEqual(found["trees"], {"launchd_sim": [1, 4, 19], "Python": [1, 3, 4]})

    def test_a_loop_of_parents_ends(self):
        self.assertIn(load_peak.tree_top(1000, {1000: (1001, "a", 1), 1001: (1000, "b", 1)}), (1000, 1001))

    def test_the_line_names_the_trees(self):
        line = load_peak.words(load_peak.take(496.42, read=lambda: (LISTED, 5)))
        self.assertIn("highest load, over 5 s: 496.4 at ", line)
        self.assertIn("with 23 threads of this user's ready to run: 19 under launchd_sim (1 tree, 4 processes), "
                      "4 under Python (1 tree, 3 processes)", line)

    def test_a_load_that_cannot_be_read_is_none(self):
        library = Mock()
        library.host_statistics.return_value = 5
        with patch.object(load_peak.resources, "_mach", return_value=(library, 1)):
            self.assertIsNone(load_peak.load())


class WatchTests(unittest.TestCase):
    def test_the_reading_with_the_most_threads_is_kept(self):
        watch = load_peak.Watch(load=lambda: 500.0, take=Mock(side_effect=[reading(300), reading(900), reading(400)]))
        for _ in range(3): watch.look()
        self.assertEqual(watch.peak["runnable"], 900)

    def test_nothing_is_counted_under_the_limit_or_without_a_load(self):
        take = Mock()
        for load in (load_peak.LIMIT - 1, None):
            load_peak.Watch(load=lambda: load, take=take).look()
        take.assert_not_called()

    def test_a_reading_that_fails_is_left_out(self):
        watch = load_peak.Watch(load=lambda: 500.0, take=Mock(side_effect=OSError("boom")))
        watch.look()
        self.assertIsNone(watch.peak)

    def test_it_looks_while_the_command_runs_and_ends_with_it(self):
        looked = threading.Event()
        def take(_load):
            looked.set()
            return reading(300)
        with load_peak.Watch(load=lambda: 500.0, take=take, poll=0.001) as watch:
            self.assertTrue(looked.wait(stretched(10)))
        watch.thread.join(stretched(10))
        self.assertFalse(watch.thread.is_alive())
        self.assertEqual(watch.peak["runnable"], 300)


class ReceiptTests(unittest.TestCase):
    def kept(self, receipt, peak, error=None):
        """What was said around a command during which the watch found peak, and which raised error."""
        with patch.object(load_peak, "Watch") as made, patch("sys.stderr") as said:
            made.return_value.__enter__ = Mock()
            made.return_value.__exit__ = Mock(return_value=False)
            made.return_value.peak = peak
            try:
                with cli.load_peak_kept(receipt):
                    if error is not None: raise error
            except TimeoutError:
                pass
        return "".join(call.args[0] for call in said.write.call_args_list)

    def test_the_receipt_keeps_the_peak_beside_the_start_and_the_end(self):
        receipt = {"hostReadings": {"start": {"bootedSimulators": 0}}}
        said = self.kept(receipt, reading(900))
        with patch.object(cli.host_readings, "take", return_value={"bootedSimulators": 2}), patch("sys.stderr"):
            cli.host_readings_ended(receipt, {"bootedSimulators": 0})
        self.assertEqual(set(receipt["hostReadings"]), {"start", "peak", "end"})
        self.assertIn("queuekeeper host: highest load, over 5 s: 500", said)

    def test_a_command_stopped_at_its_limit_keeps_it_too(self):
        receipt = {}
        self.kept(receipt, reading(900), TimeoutError("limit"))
        self.assertEqual(receipt["hostReadings"]["peak"]["runnable"], 900)

    def test_a_quiet_run_says_and_keeps_nothing(self):
        receipt = {}
        self.assertEqual(self.kept(receipt, None), "")
        self.assertEqual(receipt, {})


if __name__ == "__main__":
    unittest.main()

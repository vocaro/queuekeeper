"""A lane's log as Queuekeeper reads it, judged in the core so that every UI says the same (queuekeeper.log_index):
what its name says, what kind each line is, and how its run ended. The index itself is tested through the
dashboard's Logs tab in tests/visibility/test_dashboard.py."""
from pathlib import Path
import tempfile
import time
import unittest

import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import log_index

LINES = ["progress: here", "== core.test_a.A[1]: OK (2 tests, 0.1s)", "test_one (core.test_a.A.test_one) ... ok",
         "remote: heartbeat 2026-11-17T06:57:51Z: gate on build-host, 5m 00s in", "remote: copied 3 files",
         "== core.test_b.B[1]: FAILED (failures=1) (3 tests, 31.1s)", "FAIL: test_two (core.test_b.B.test_two)",
         "Traceback (most recent call last):", '  File "x.py", line 3, in test_two', "AssertionError: [] != [1]", "after",
         "queuekeeper unittest: 5 tests (0 skipped) in 2 processes, 8 at a time, 1.5s: FAILED: core.test_b.B[1]"]
KINDS = [["", None], ["suite-ok", "pass"], ["", "pass"], ["beat", None], ["remote", None], ["suite-bad", "failed"],
         ["fail", "failed"], ["trace", "failed"], ["trace", "failed"], ["trace", "failed"], ["", "failed"], ["summary", None]]


class Names(unittest.TestCase):
    def test_a_queue_logs_name_says_its_round_commit_and_lane_and_a_reruns_test_and_try(self):
        self.assertEqual(log_index.named("20261116-212941-9f43197f-gate.log"), {"round": "20261116-212941", "commit": "9f43197f", "lane": "gate"})
        self.assertEqual(log_index.named("20261116-212941-9f43197f-rerun-2-3.log"),
                         {"round": "20261116-212941", "commit": "9f43197f", "lane": "rerun", "test": 2, "attempt": 3})
        self.assertIsNone(log_index.named("worker.log"))

    def test_a_round_began_at_its_names_local_time(self):
        self.assertEqual(log_index.round_time("20261116-212941"), time.mktime((2026, 11, 16, 21, 29, 41, 0, 0, -1)))
        self.assertIsNone(log_index.round_time("not a round"))


class Lines(unittest.TestCase):
    def test_each_line_is_a_failure_a_suites_result_a_trace_a_summary_a_heartbeat_or_plain(self):
        found, carry = log_index.kinds(LINES)
        self.assertEqual(found, KINDS)
        self.assertEqual(carry, (False, None))

    def test_a_stretch_carries_on_from_the_state_the_lines_before_it_left(self):
        found, carry = log_index.kinds(LINES[:9])
        self.assertEqual(log_index.kinds(LINES[9:], carry)[0], KINDS[9:])
        self.assertEqual(carry, (True, "failed"))

    def test_kinds_travel_as_runs(self):
        self.assertEqual(log_index.runs([["", None], ["", None], ["fail", "failed"], ["", None]]),
                         [["", None, 2], ["fail", "failed", 1], ["", None, 1]])

    def test_the_state_before_a_line_is_read_from_the_lines_before_it(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "gate.log"
            text = "\n".join(LINES) + "\n"
            path.write_text(text)
            at = len("\n".join(LINES[:9])) + 1  # where the line after the traceback's File line starts
            self.assertEqual(log_index.carry_at(path, at), (True, "failed"))
            self.assertEqual(log_index.carry_at(path, at, log_index.index(path, len(text))), (True, "failed"))
            self.assertIsNone(log_index.carry_at(path, 0))

    def test_a_stretch_is_split_into_lines_as_a_page_splits_it(self):
        self.assertEqual((log_index.split("a\nb\n"), log_index.split("a\nb"), log_index.split("")), (["a", "b"], ["a", "b"], []))


class Outcomes(unittest.TestCase):
    def test_a_run_passed_failed_or_was_flaky_by_its_status_and_its_reruns(self):
        self.assertEqual([log_index.outcome({"status": status}) for status in (0, 3, 1)], ["passed", "unmeasured", "failed"])
        self.assertEqual(log_index.outcome({"status": 1}, [{"status": 0}, {"status": 0}]), "flaky")
        self.assertEqual(log_index.outcome({"status": 1}, [{"status": 0}, {"status": 1}]), "failed")

    def test_a_run_with_no_result_is_running_while_it_is_written_and_unknown_after(self):
        self.assertEqual(log_index.outcome({"running": True}, now=1000.0), "running")
        self.assertEqual(log_index.outcome({"modified": 990.0}, now=1000.0), "running")
        self.assertEqual(log_index.outcome({"modified": 900.0}, now=1000.0), "unknown")

    def test_a_summary_says_how_many_tests_ran_and_whether_they_passed(self):
        self.assertEqual(log_index.tests(LINES[-1]), 5)
        self.assertIsNone(log_index.tests("nothing"))
        self.assertFalse(log_index.passed(LINES[-1]))
        self.assertTrue(log_index.passed("queuekeeper unittest: 1 tests (0 skipped): OK (command exit 0)"))

    def test_each_failing_test_counts_once(self):
        self.assertEqual([one["line"] for one in log_index.unique([{"test": "a", "line": 1}, {"test": "b", "line": 2}, {"test": "a", "line": 3}])],
                         [1, 2])


if __name__ == "__main__":
    unittest.main()

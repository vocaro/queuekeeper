"""The search for the entry that brings a failure, by the verdicts of single runs of the failed test
(failure_trace, vocaro/queuekeeper#692)."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import failure_trace
from queuekeeper.failure_trace import FAILED, FLAKY, FOUND, ON_MAIN, PASSED, TOGETHER, UNCLEAR, UNKNOWN


class Search(unittest.TestCase):
    def search(self, count, fails, alone=None, added=False):
        """trace's answer when a run fails as fails(the set of entries on main) says, which may give a verdict."""
        self.runs = []

        def run(kind, index):
            self.runs.append((kind, index))
            verdict = fails(set(range(index)) if kind == "prefix" else {index})
            return verdict if isinstance(verdict, str) else FAILED if verdict else PASSED

        answer = failure_trace.trace(run, count, set(range(count)) if alone is None else alone, added)
        return answer["outcome"], answer["entry"], answer["main"]

    def test_a_test_that_main_fails_only_sometimes_is_flaky_there_and_blames_nobody(self):
        for verdicts in ([FAILED, PASSED], [FAILED, FAILED, PASSED]):
            with self.subTest(verdicts=verdicts):
                answers = iter(verdicts)
                self.assertEqual(self.search(4, lambda entries: next(answers)), (FLAKY, None, False))
                self.assertEqual(self.runs, [("prefix", 0)] * len(verdicts))

    def test_a_run_on_main_with_no_clear_answer_after_a_failure_does_not_say_that_main_is_broken(self):
        answers = iter([FAILED, UNCLEAR])
        self.assertEqual(self.search(4, lambda entries: next(answers)), (UNKNOWN, None, None))

    def test_a_lone_entry_is_only_tried_on_main(self):
        self.assertEqual(self.search(1, lambda entries: bool(entries)), (FOUND, 0, True))
        self.assertEqual(self.runs, [("prefix", 0)])
        self.assertEqual(self.search(1, lambda entries: True), (ON_MAIN, None, False))

    def test_each_entry_of_a_batch_is_found_in_a_few_runs(self):
        for culprit in range(15):
            with self.subTest(culprit=culprit):
                self.assertEqual(self.search(15, lambda entries: culprit in entries), (FOUND, culprit, True))
                # main, at most four halvings of 15, and the entry alone twice.
                self.assertLessEqual(len(self.runs), 7)

    def test_a_test_that_fails_on_main_blames_no_entry_and_runs_only_there(self):
        self.assertEqual(self.search(6, lambda entries: True), (ON_MAIN, None, False))
        self.assertEqual(self.runs, [("prefix", 0)] * failure_trace.MAIN_RUNS)

    def test_entries_that_fail_only_together_blame_neither(self):
        self.assertEqual(self.search(4, lambda entries: {1, 2} <= entries), (TOGETHER, 2, True))

    def test_of_two_entries_that_each_fail_it_one_is_found(self):
        outcome, entry, _ = self.search(4, lambda entries: entries & {1, 3})
        self.assertEqual(outcome, FOUND)
        self.assertIn(entry, {1, 3})

    def test_an_entry_that_does_not_apply_alone_is_judged_by_the_prefixes_around_it(self):
        self.assertEqual(self.search(4, lambda entries: 2 in entries, alone={0, 1}), (FOUND, 2, True))
        self.assertEqual(self.runs[-2:], [("prefix", 2), ("prefix", 3)])

    def test_a_run_with_no_clear_answer_blames_nobody(self):
        self.assertEqual(self.search(4, lambda entries: UNCLEAR if len(entries) == 2 else 3 in entries),
                         (UNKNOWN, None, True))
        self.assertEqual(self.search(4, lambda entries: UNCLEAR), (UNKNOWN, None, None))

    def test_a_failure_that_does_not_repeat_on_the_entry_alone_is_not_blamed_on_it(self):
        answers = iter([PASSED, FAILED, FAILED, PASSED])  # main, the first of two entries, then it alone twice
        self.assertEqual(self.search(2, lambda entries: next(answers)), (TOGETHER, 0, True))

    def test_a_test_the_batch_adds_is_not_run_on_main_and_is_missing_before_its_entry(self):
        self.assertEqual(self.search(4, lambda entries: 2 in entries or UNCLEAR, added=True), (FOUND, 2, None))
        self.assertNotIn(("prefix", 0), self.runs)


if __name__ == "__main__":
    unittest.main()

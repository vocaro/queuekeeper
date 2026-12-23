"""What both mobile runners hand a part's lane-result record (queuekeeper_mobile.results)."""
from pathlib import Path
import tempfile
import unittest

import host_isolation  # noqa: F401
from queuekeeper import lane_record
from queuekeeper_mobile import results


class Results(unittest.TestCase):
    def test_its_outcomes_are_the_records(self):
        self.assertEqual(results.OUTCOMES, lane_record.OUTCOMES)
        cases = [{"outcome": outcome} for outcome in ("passed", "expected failure", "failed", "Mystery")]
        self.assertEqual(results.counted(cases), {"passed": 2, "failed": 1, "skipped": 0, "unmeasured": 1})

    def test_shares_add_up_and_a_share_without_outcomes_leaves_the_part_incomplete(self):
        one = results.Tested(results.counted([{"outcome": "passed"}]), artifacts=({"kind": "log", "path": "a"},))
        two = results.Tested(None, incomplete="it was stopped")
        both = results.together([one, two])
        self.assertEqual((both.counts["passed"], both.incomplete, len(both.artifacts)), (1, "it was stopped", 1))
        self.assertEqual(results.together([one], "a shard did not boot").incomplete, "a shard did not boot")
        self.assertIsNone(results.together([two]).counts)

    def test_a_case_line_and_the_totals(self):
        case = {"test": "S/t", "outcome": "unmeasured", "seconds": None, "reason": "busy"}
        self.assertEqual(results.case_line("one", case), "one: unmeasured no time S/t (busy)")
        self.assertEqual(results.totals_line([case]), "0 passed, 0 failed, 0 skipped, 1 unmeasured")

    def test_kept_fields_keep_their_order_after_the_common_ones(self):
        with tempfile.TemporaryDirectory() as folder:
            path = results.write_kept(Path(folder) / "kept", "one", "qk x", 0, 3, log="a", tests=[])
            self.assertTrue(path.read_text().startswith('{\n "run": "one",\n "keptBy": "qk x",\n "status": 0,'
                                                        '\n "seconds": 3,\n "log": "a",\n "tests": []'))


if __name__ == "__main__":
    unittest.main()

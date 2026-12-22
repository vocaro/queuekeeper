"""The merge queue's decisions on a failed gate from the facts they are handed, with no worker, Git or queue
(failure_evidence, vocaro/queuekeeper#625)."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import failure_evidence as evidence


class Decisions(unittest.TestCase):
    def test_a_log_says_whether_to_rerun(self):
        for facts, step in (((None, "refusal line", False), evidence.REFUSED), ((None, None, True), evidence.PASSED),
                            ((None, None, False), evidence.UNNAMED), (([1, 2, 3], None, False), evidence.TOO_MANY),
                            (([1, 2], None, False), evidence.RERUN)):
            with self.subTest(facts=facts): self.assertEqual(evidence.read_log(*facts, 2), step)

    def test_failures_that_pass_alone_land_only_untouched_and_uncut(self):
        for facts, outcome in (((False, False, False), evidence.LAND), ((False, False, True), evidence.LAND),
                               ((True, True, False), evidence.BISECT), ((False, True, False), evidence.REGATE),
                               ((False, True, True), evidence.BISECT)):
            with self.subTest(facts=facts): self.assertEqual(evidence.after_passing_alone(*facts), outcome)
        self.assertEqual((evidence.once(False), evidence.once(True)), (evidence.REGATE, evidence.BISECT))

    def test_a_gate_whose_tests_passed_names_the_one_remover_or_is_no_verdict(self):
        found, identifier, words = evidence.passed_gate("gate", None, {}, 2, "teardown failed")
        self.assertEqual((found.outcome, found.at_once, identifier), (evidence.VOIDED, False, None))
        self.assertIn("teardown failed", words)
        found, identifier, words = evidence.passed_gate("gate", "1 fewer", {"e1": "2 tests"}, 2, None)
        self.assertEqual((found, identifier), (None, "e1"))
        self.assertIn("only e1 removes tests", words)
        for removing, said in (({}, "no entry of the batch's 2 removes tests"),
                               ({"e1": "a", "e2": "b"}, "2 entries of the batch's 2 remove tests (e1: a; e2: b)")):
            with self.subTest(removing=removing):
                found, identifier, words = evidence.passed_gate("gate", "1 fewer", removing, 2, None)
                self.assertEqual((found.outcome, found.at_once, identifier), (evidence.VOIDED, True, None))
                self.assertIn(said, found.cause)

    def test_blame_takes_one_culprit_and_doubts_the_rest(self):
        self.assertEqual(evidence.reached_entry("t", {"e1": "why"}, 2), ("e1", "why", None))
        for reached, said in (({}, "reaches no entry"), ({"e1": "a", "e2": "b"}, "reaches 2 entries")):
            self.assertIn(said, evidence.reached_entry("t", reached, 2)[2])
        self.assertEqual(evidence.one_culprit({"e1"}, ["w"], {"t": "e1"}), ("e1", None))
        self.assertIn("different entries", evidence.one_culprit({"e1", "e2"}, ["w"], {})[1])
        self.assertIn("which the batch adds or changes", evidence.one_culprit({"e1"}, ["w"], {"t": "e2"})[1])

    def test_a_refusal_is_one_entrys_only_without_doubt(self):
        self.assertEqual(evidence.refusal_culprit({"m"}, {"e1": "how"}, None, 2), ("e1", "how", None))
        for facts, said in ((({"m"}, {"e1": "how"}, "unreadable"), "unreadable"),
                            ((set(), {}, None), "names no test module"), (({"m"}, {}, None), "brings it"),
                            (({"m"}, {"e1": "a", "e2": "b"}, None), "2 entries of the batch's 2 bring it")):
            with self.subTest(facts=facts):
                identifier, reason, because = evidence.refusal_culprit(*facts, 2)
                self.assertIsNone(identifier)
                self.assertIn(said, because)

    def test_two_attempts_are_two_values(self):
        first = evidence.Evidence(evidence.CONFIRMED, confirmed={"tests": {}}, repeated=True)
        second = evidence.Evidence(evidence.LAND, flakes=[], passed_alone=True)
        self.assertEqual((second.confirmed, second.repeated), (None, False))
        self.assertEqual((first.flakes, first.passed_alone), (None, False))
        with self.assertRaises(AttributeError): first.outcome = evidence.LAND


if __name__ == "__main__":
    unittest.main()

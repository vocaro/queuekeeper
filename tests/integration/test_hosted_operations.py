"""A hosted round driven by a fake that has only hosted_batches.Operations: no worker, no queue (vocaro/queuekeeper#626).
It returns what the merge queue is to do with the entries, and settles none itself."""
import dataclasses
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import hosted_batches, hosted_validation, merge_queue as mq
from test_support.hosted_batches import HostedProject
from test_support.queue import run

USES = ()


class FakeOperations:
    """Each method of hosted_batches.Operations, over entry records held here. calls names what was asked, in order."""
    def __init__(self, project):
        self.project, self.records, self.calls = project, {}, []
        self.lapsed, self.checks_failed, self.isolated, self.reusable = set(), False, False, True
        self.local = hosted_batches.LocalGate("passed", measured={"seconds": 1}, executions={})
        self.evidence = []

    def say(self, words): self.calls.append("say")
    def prepare(self): self.calls.append("prepare")
    def entry(self, identifier): return self.records.get(identifier)

    def withdraw_lapsed(self, github, entries):
        self.calls.append("withdraw_lapsed")
        return any(entry["id"] in self.lapsed for entry in entries)

    def original_checks_failed(self, entries):
        self.calls.append("original_checks_failed")
        return self.checks_failed

    def integrate(self, selected, base):
        self.calls.append("integrate")
        head = base
        for entry in selected:
            tree = run(self.project.repo, "git", "merge-tree", "--write-tree", head, entry["tip"])
            head = run(self.project.repo, "git", "commit-tree", tree, "-p", head, "-p", entry["tip"], "-m", "Merge")
        return hosted_batches.Candidate(list(selected), head)

    def stage(self, entries, head, alone):
        self.calls.append("stage")
        return self.isolated

    def reuse_local_pass(self, head, executions):
        self.calls.append("reuse_local_pass")
        return self.reusable

    def begin(self, entries, head, base): self.calls.append("begin")

    def gate(self, head):
        self.calls.append("gate")
        return self.local

    def record_evidence(self, entries, checks, number, log, status):
        self.calls.append("record_evidence")
        self.evidence.append((checks["verdict"], checks["revision"], number, status))

    def forget_evidence(self, entries): self.calls.append("forget_evidence")
    def waiting(self, words): self.calls.append("waiting")


def operations_of(protocol):
    return {name for name, value in vars(protocol).items() if callable(value) and not name.startswith("_")}


class FakeAlone(HostedProject):
    def setUp(self):
        super().setUp()
        self.operations = FakeOperations(self)
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)

    def round(self, *numbers, mode="hosted", selected=None):
        """A Round over pull requests 7, 8, ...: made once, then as a restarted worker would have it."""
        entries = []
        for number in numbers:
            request = self.pull(number, f"{number}.txt")
            entry = {"id": f"e{number}", "tip": request["head"], "state": "queued", "pullRequest": request}
            entry["originalChecks"] = {"verdict": "passed", "revision": entry["tip"]}
            self.operations.records[entry["id"]] = entry
            entries.append(entry)
        config = {"pullRequests": {"validation": mode, "originalChecks": [{"name": "Original CI", "appId": 123}],
                                   "candidateChecks": [{"name": "Candidate CI", "appId": 123}]}}
        run(self.repo, "git", "fetch", "-q", "origin")
        base = run(self.repo, "git", "rev-parse", "origin/main")
        return hosted_batches.Round(entries if selected is None else selected, base, config, self.repo, self.repo,
                                    self.repo, self.scratch, self.scratch)

    def drive(self, inputs):
        return hosted_batches.run_round(inputs, self.operations)

    def journaled(self):
        return hosted_batches.active(self.round(selected=[]))

    def test_the_fake_has_the_documented_operations_and_nothing_stands_in_for_a_worker(self):
        self.assertEqual(operations_of(FakeOperations), operations_of(hosted_batches.Operations))
        self.assertFalse(hasattr(FakeOperations, "__getattr__"))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            self.round(7).base = "0" * 40

    def test_nothing_to_do(self):
        self.assertIsInstance(self.drive(self.round(selected=[])), hosted_batches.Idle)
        self.assertIsInstance(self.drive(self.round(7, mode="local")), hosted_batches.Idle)

    def test_success_is_returned_for_the_queue_to_settle(self):
        for mode in ("hosted", "combined"):
            with self.subTest(mode=mode):
                number = 7 if mode == "hosted" else 8
                inputs = self.round(number, mode=mode)
                merged = self.drive(inputs)
                self.assertIsInstance(merged, hosted_batches.Merged)
                self.assertEqual([entry["id"] for entry in merged.remaining], [f"e{number}"])
                self.assertEqual(merged.base, inputs.base)
                self.assertEqual(merged.checks["revision"], merged.head)
                self.assertEqual(merged.gate, {"seconds": 1} if mode == "combined" else None)
                self.assertEqual(self.parents(merged.merge), [merged.base, merged.head])
                # Nothing is settled here: the journal stands, unsettled, until the queue has settled.
                self.assertEqual(self.operations.records[f"e{number}"]["state"], "queued")
                journal = hosted_batches.read(inputs)
                self.assertTrue(journal["merging"])
                self.assertNotIn("settled", journal)
                # A restart before settlement finds the same merge, and merges and creates nothing again.
                again = self.drive(inputs)
                self.assertEqual((again.head, again.merge), (merged.head, merged.merge))
                hosted_batches.retire(inputs, self.operations, again)
                self.assertFalse(hosted_batches.active(inputs))
        self.assertEqual(len(self.github.created), 2)
        self.assertEqual(self.github.merges, self.github.created)

    def test_a_restart_after_settlement_leaves_nothing_to_settle(self):
        inputs = self.round(7)
        merged = self.drive(inputs)
        self.operations.records["e7"]["state"] = mq.LANDED
        with patch.object(hosted_batches, "cleanup", side_effect=RuntimeError("the worker died")), \
                self.assertRaises(RuntimeError):
            hosted_batches.retire(inputs, self.operations, merged)
        self.assertTrue(hosted_batches.read(inputs)["settled"])
        again = self.drive(inputs)
        self.assertEqual(again.remaining, [])
        hosted_batches.retire(inputs, self.operations, again)
        self.assertFalse(hosted_batches.active(inputs))
        self.assertEqual(len(self.github.merges), 1)

    def test_a_pending_check_holds_with_the_candidate_kept(self):
        self.verdict = "cancelled"
        inputs = self.round(7)
        with self.assertRaisesRegex(mq.Hold, "waiting for hosted batch PR #100"):
            self.drive(inputs)
        self.assertEqual(self.operations.evidence[-1][0], "waiting")
        self.assertEqual(self.operations.evidence[-1][3], 75)
        self.assertTrue(hosted_batches.active(inputs))
        self.assertEqual(self.github.merges, [])

    def test_a_failed_candidate_is_retired_and_returned(self):
        self.verdict = "failure"
        for numbers in ((7,), (8, 9)):
            with self.subTest(numbers=numbers):
                inputs = self.round(*numbers)
                rejected = self.drive(inputs)
                self.assertIsInstance(rejected, hosted_batches.Rejected)
                self.assertEqual([entry["id"] for entry in rejected.entries], [f"e{number}" for number in numbers])
                self.assertEqual(rejected.why, "hosted batch checks failed: Candidate CI: failure")
                self.assertTrue(rejected.log.is_file())
                # The journal stands until the queue has settled, and a restart before that returns the same failure.
                created, checked = len(self.github.created), len(self.candidate_verdicts)
                self.assertEqual(self.github.requests[99 + created]["state"], "closed")
                self.assertEqual(self.drive(inputs), rejected)
                self.assertEqual((len(self.github.created), len(self.candidate_verdicts)), (created, checked))
                hosted_batches.discard(inputs)
                self.assertFalse(hosted_batches.active(inputs))

    def test_drift_and_withdrawal_retire_the_candidate_and_requeue(self):
        def moved():
            run(self.repo, "git", "push", "-q", "origin", f"{self.commit('moved', 'moved-7')}:refs/heads/main")

        for name, number, change in (
                ("main moved", 7, moved), ("label removed", 8, lambda: self.operations.lapsed.add("e8")),
                ("entry removed", 9, lambda: self.operations.records["e9"].update(state=mq.REMOVED))):
            with self.subTest(name):
                self.verdict = lambda head: change() or "success"
                inputs = self.round(number)
                requeued = self.drive(inputs)
                self.assertIsInstance(requeued, hosted_batches.Requeue)
                self.assertEqual([entry["id"] for entry in requeued.entries], [f"e{number}"])
                self.assertFalse(hosted_batches.active(inputs))
        self.assertEqual(self.github.merges, [])

    def test_a_resumed_batch_with_a_missing_record_is_retired_and_requeues_the_rest(self):
        self.verdict = "cancelled"
        inputs = self.round(7, 8)
        with self.assertRaises(mq.Hold): self.drive(inputs)
        del self.operations.records["e7"]
        requeued = self.drive(inputs)
        self.assertIsInstance(requeued, hosted_batches.Requeue)
        self.assertEqual([entry["id"] for entry in requeued.entries], ["e8"])
        self.assertFalse(hosted_batches.active(inputs))

    def test_each_combined_local_outcome(self):
        gate = hosted_batches.LocalGate
        for number, local, expected in (
                (7, gate("withdrawn"), hosted_batches.Requeue), (8, gate("failed", "log"), hosted_batches.Rejected),
                (9, gate("no verdict", "log"), "combined local validation gave no verdict; see log"),
                (10, gate("no verdict", "log", hook=True), "combined local pre-push hook gave no verdict. See log"),
                (11, gate("unverified"), "did not verify the exact hosted candidate and required isolation")):
            with self.subTest(local.outcome, number=number):
                self.operations.local = local
                inputs = self.round(number, mode="combined")
                if isinstance(expected, str):
                    with self.assertRaisesRegex(mq.Hold, expected): self.drive(inputs)
                    hosted_batches.journal_path(inputs).unlink()
                else:
                    outcome = self.drive(inputs)
                    self.assertIsInstance(outcome, expected)
                    if expected is hosted_batches.Rejected: hosted_batches.discard(inputs)
                    self.assertFalse(hosted_batches.active(inputs))
        self.assertEqual(self.github.created, [])

    def test_hosted_only_refuses_a_candidate_that_needs_isolation(self):
        self.operations.isolated = True
        with self.assertRaisesRegex(mq.Hold, "hosted-only validation cannot satisfy"):
            self.drive(self.round(7))
        self.assertEqual(self.github.created, [])

    def test_a_recorded_local_pass_is_gated_again_without_its_receipts(self):
        self.verdict = "cancelled"
        inputs = self.round(7, mode="combined")
        with self.assertRaises(mq.Hold): self.drive(inputs)
        with self.assertRaises(mq.Hold): self.drive(inputs)
        self.assertEqual(self.operations.calls.count("gate"), 1)
        self.operations.reusable = False
        with self.assertRaises(mq.Hold): self.drive(inputs)
        self.assertEqual(self.operations.calls.count("gate"), 2)


if __name__ == "__main__":
    unittest.main()

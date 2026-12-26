"""The order in which a hosted round writes: its journal, the entries, Git and GitHub, on each path and through a
restart (vocaro/queuekeeper#626). A change to the order changes what a restart finds, so each path's is spelled out."""
import contextlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import hosted_batches, hosted_validation, merge_queue as mq, pull_requests
from test_support.hosted_batches import HostedProject
from test_support.queue import run

USES = ()


class WriteOrder(HostedProject):
    def setUp(self):
        super().setUp()
        self.trace, self.names = [], {}
        saved, unlinked, git = hosted_batches.save, Path.unlink, pull_requests.git

        def save(queue, batch):
            words = [key for key in ("creating", "number", "localPassed", "merging", "rejected", "settled") if batch.get(key)]
            verdict = (batch.get("candidateChecks") or {}).get("verdict")
            self.trace.append(" ".join(["journal", *words, *([f"checks={verdict}"] if verdict else [])]))
            saved(queue, batch)

        def unlink(path, *args, **kwargs):
            if path.name == hosted_batches.JOURNAL: self.trace.append("journal removed")
            unlinked(path, *args, **kwargs)

        def pushed(root, *words):
            if words[0] == "push" and "queuekeeper/batch/" in words[-1]:
                self.trace.append("branch delete" if words[-1].startswith(":") else "branch push")
                if self.fail_delete and words[-1].startswith(":"):
                    self.fail_delete = False
                    return 1, "", "lost the connection"
            return git(root, *words)

        self.fail_delete = False
        self.enterContext(patch.object(hosted_batches, "save", side_effect=save))
        self.enterContext(patch.object(Path, "unlink", unlink))
        self.enterContext(patch.object(pull_requests, "git", side_effect=pushed))
        for name in ("protection", "create_batch", "merge", "close"):
            self.spy(self.github, name, lambda *args, name=name: f"github {name}")
        self.spy(self.github, "request", lambda number: f"github read {'batch' if number >= 100 else number}")
        self.spy(mq.Queue, "settle", lambda queue, entry, state, **fields: f"settle {self.label(entry)} {state}")
        self.spy(mq.Queue, "mark", lambda queue, entries, state: f"mark {state} {self.labels_of(entries)}")
        self.spy(mq.Queue, "record", lambda queue, entry, **fields: None if set(fields) <= {"stopsWhenRemoved"}
                 else f"record {self.label(entry)} {','.join(sorted(fields))}")
        self.spy(mq.Queue, "drop_field", lambda queue, entries, key: f"drop {key}" if "atch" in key or "andidate" in key
                 else None)
        self.spy(mq.Worker, "gate", lambda worker, *args, **kwargs: "gate")
        self.spy(mq.Worker, "settle_pushed", lambda worker, batch, *args, **kwargs: f"settle pushed {len(batch)}")
        self.spy(mq.Worker, "passed", lambda worker, count: f"passed {count}")
        self.spy(mq.Worker, "failed", lambda worker, entries, log, *args, **kwargs: f"failed {len(entries)}")

    def spy(self, owner, name, words):
        real = getattr(owner, name)

        def spied(*args, **kwargs):
            said = words(*args, **kwargs)
            if said: self.trace.append(said)
            return real(*args, **kwargs)
        self.enterContext(patch.object(owner, name, spied))

    def label(self, entry):
        return self.names.get(entry["id"], "?")

    def labels_of(self, entries):
        return " ".join(self.label(entry) for entry in entries)

    def submit(self, number, name):
        identifier = self.queue(self.pull(number, name))
        self.names[identifier] = f"e{number}"
        return identifier

    def drive(self, status=0):
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), status)

    def resume(self):
        mq.Queue(self.repo).hold_file.unlink()
        self.trace.append("resume")

    def expect(self, name):
        self.assertEqual([step.strip() for step in self.trace], [step.strip() for step in ORDER[name].split("|")][:-1])

    def test_hosted_batch_lands(self):
        self.hosted()
        self.submit(7, "one.txt")
        self.submit(8, "two.txt")
        self.drive()
        self.expect("lands")

    def test_combined_batch_lands(self):
        self.hosted("combined")
        self.submit(7, "one.txt")
        self.drive()
        self.expect("combined")

    def test_a_pending_check_holds_and_resumes(self):
        self.hosted()
        self.submit(7, "one.txt")
        self.verdict = "cancelled"
        with patch.object(mq, "CLEARING_WAITS", ()): self.drive(1)
        self.verdict = "success"
        self.resume()
        self.drive()
        self.expect("pending")

    def test_a_lost_create_reply(self):
        self.hosted()
        self.submit(7, "one.txt")
        self.github.lost_create_reply = True
        self.drive()
        self.expect("lost-create")

    def test_a_lost_merge_reply_restarts_before_settlement(self):
        self.hosted()
        self.submit(7, "one.txt")
        self.github.lost_reply = True
        self.drive()
        self.expect("lost-merge")

    def test_a_restart_after_settlement_retires_without_settling_again(self):
        self.hosted()
        entry = self.submit(7, "one.txt")
        self.fail_delete = True
        self.drive()
        self.assertEqual(self.state(entry)["state"], "landed")
        self.assertEqual(self.trace.count("settle e7 landed"), 1)
        self.assertEqual(len(self.github.merges), 1)
        self.assertEqual(run(self.repo, "git", "ls-remote", "origin", "refs/heads/queuekeeper/batch/*"), "")
        self.expect("after-settlement")

    def test_a_restart_between_two_settlements(self):
        self.hosted()
        first, second = self.submit(7, "one.txt"), self.submit(8, "two.txt")
        settle, crashed = mq.Queue.settle, []

        def crash(queue, entry, state, **fields):
            if entry["id"] == second and not crashed:
                crashed.append(True)
                raise RuntimeError("the worker died")
            return settle(queue, entry, state, **fields)
        with patch.object(mq.Queue, "settle", crash): self.drive(1)
        self.resume()
        self.drive()
        for entry in (first, second): self.assertEqual(self.state(entry)["state"], "landed")
        self.assertEqual(len(self.github.merges), 1)
        self.expect("between-settlements")

    def test_a_lone_failure(self):
        self.hosted()
        entry = self.submit(7, "one.txt")
        self.verdict = "failure"
        self.drive()
        state = self.state(entry)
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["why"], "hosted batch checks failed: Candidate CI: failure")
        self.assertEqual(Path(state["log"]).parent, mq.Queue(self.repo).logs)
        self.expect("lone-failure")

    def test_a_batch_failure_bisects(self):
        self.hosted()
        self.submit(7, "one.txt")
        self.submit(8, "two.txt")
        self.verdict = lambda head: "failure" if {"one.txt", "two.txt"} <= set(
            run(self.repo, "git", "ls-tree", "--name-only", head).split()) else "success"
        self.drive()
        self.expect("bisect")

    def test_a_removed_label_retires_the_batch(self):
        self.hosted()
        self.submit(7, "one.txt")

        def withdrawn(head):
            self.github.labels[7] = []
            return "success"
        self.verdict = withdrawn
        self.drive()
        self.expect("withdrawn")

    def test_a_removed_entry_retires_the_batch_on_restart(self):
        self.hosted()
        entry = self.submit(7, "one.txt")
        self.submit(8, "two.txt")
        self.verdict = "cancelled"
        with patch.object(mq, "CLEARING_WAITS", ()): self.drive(1)
        queue = mq.Queue(self.repo)
        queue.settle(self.state(entry), mq.REMOVED, removedWhy="withdrawn")
        self.verdict = "success"
        self.resume()
        self.drive()
        self.expect("removed-on-restart")

    def test_a_combined_local_failure(self):
        self.hosted("combined")
        entry = self.submit(7, "bad.txt")
        self.drive()
        self.assertEqual(self.state(entry)["state"], "failed")
        self.assertIn("the queue's lanes fail on this commit", self.state(entry)["why"])
        self.assertEqual(self.github.created, [])
        self.expect("combined-failure")

    def test_a_combined_batch_failure_bisects(self):
        self.hosted("combined")
        first, second = self.submit(7, "one.txt"), self.submit(8, "bad.txt")
        self.drive()
        self.assertEqual(self.state(first)["state"], "landed")
        self.assertEqual(self.state(second)["state"], "failed")
        self.expect("combined-bisect")

    def test_a_combined_gate_without_the_required_isolation_receipt_holds(self):
        self.hosted("combined")
        entry = self.submit(7, "one.txt")
        with patch.object(mq.Worker, "isolated_pass", return_value=False), \
                patch.object(mq.Worker, "entry_isolation", return_value={"gate": "vm"}), \
                patch.object(mq.Worker, "gate", lambda worker, *args, **kwargs: (0, "log")), \
                patch.object(mq, "CLEARING_WAITS", ()):
            self.drive(1)
        self.assertEqual(self.state(entry)["state"], "queued")
        self.assertIn("did not verify the exact hosted candidate and required isolation", mq.Queue(self.repo).held())
        self.assertEqual(self.github.created, [])
        self.expect("isolation-mismatch")

    def test_a_recorded_local_pass_without_its_receipt_is_gated_again(self):
        self.hosted("combined")
        self.submit(7, "one.txt")
        self.verdict = "cancelled"
        with patch.object(mq, "CLEARING_WAITS", ()): self.drive(1)
        self.verdict = "success"
        self.resume()
        with patch.object(mq.Worker, "entry_isolation", return_value={"gate": "vm"}), \
                patch.object(mq.Worker, "isolated_pass", side_effect=[False, True, True]), \
                patch.object(mq.Worker, "gate", lambda worker, *args, **kwargs: self.trace.append("gate") or (0, "log")):
            self.drive()
        self.expect("stale-receipt")

    def test_hosted_only_refuses_required_isolation(self):
        self.hosted()
        self.submit(7, "one.txt")
        with patch.object(mq.Worker, "entry_isolation", return_value={"gate": "vm"}): self.drive(1)
        self.assertIn("hosted-only validation cannot satisfy", mq.Queue(self.repo).held())
        self.expect("hosted-only-isolation")

    def test_an_unverified_creation_is_not_cleaned_up(self):
        self.hosted()
        self.submit(7, "one.txt")

        def create(batch):
            raise mq.Hold(mq.CLEARS, "no reply")
        with patch.object(self.github, "create_batch", create), patch.object(mq, "CLEARING_WAITS", ()):
            self.drive(1)
        run(self.repo, "git", "push", "-q", "origin", f"{self.commit('moved', 'main-moves')}:refs/heads/main")
        self.resume()
        with patch.object(mq, "CLEARING_WAITS", ()): self.drive(1)
        self.assertIn("is unverified", mq.Queue(self.repo).held())
        self.expect("unverified-creation")


# Each path's writes, as recorded before the hosted round was split from the worker (vocaro/queuekeeper#626), except that a
# failure is journaled and its journal removed only once it is settled (vocaro/queuekeeper#594), and that a combined
# batch's originals are read again once its local gate has passed: journal saves
# with what the journal then held, entry writes, GitHub calls, and the batch branch's pushes.
ORDER = {
    "lands": """
        mark queued | github read 7 | github read 8 | record e7 originalChecks | record e8 originalChecks |
        github protection | journal | drop candidateChecks | drop batchPullRequest | mark testing e7 e8 | branch push |
        journal creating | github create_batch | journal creating number | journal creating number checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | record e8 batchPullRequest,candidateChecks,logs |
        github read 7 | github read 8 | github protection | github read batch | journal creating number checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | record e8 batchPullRequest,candidateChecks,logs |
        github read 7 | github read 8 | record e7 originalChecks | record e8 originalChecks |
        journal creating number merging checks=passed | github merge | github read batch | github read 7 |
        github read 8 | record e7 batchPullRequest,candidateChecks | record e8 batchPullRequest,candidateChecks |
        settle pushed 2 | settle e7 landed | settle e8 landed | passed 2 |
        journal creating number merging settled checks=passed | branch delete | journal removed |
    """,
    "combined": """
        mark queued | github read 7 | record e7 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e7 | gate | journal localPassed | github read 7 | branch push |
        journal creating localPassed | github create_batch | journal creating number localPassed |
        journal creating number localPassed checks=passed | record e7 batchPullRequest,candidateChecks,logs |
        github read 7 | github protection | github read batch | journal creating number localPassed checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | github read 7 | record e7 originalChecks |
        journal creating number localPassed merging checks=passed | github merge | github read batch | github read 7 |
        record e7 batchPullRequest,candidateChecks | settle pushed 1 | settle e7 landed | passed 1 |
        journal creating number localPassed merging settled checks=passed | branch delete | journal removed |
    """,
    "pending": """
        mark queued | github read 7 | record e7 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e7 | branch push | journal creating | github create_batch |
        journal creating number | journal creating number checks=waiting |
        record e7 batchPullRequest,candidateChecks,logs | mark queued e7 | resume | mark queued | github read batch |
        github read 7 | record e7 originalChecks | mark testing e7 | github read batch |
        journal creating number checks=passed | record e7 batchPullRequest,candidateChecks,logs | github read 7 |
        github protection | github read batch | journal creating number checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | github read 7 | record e7 originalChecks |
        journal creating number merging checks=passed | github merge | github read batch | github read 7 |
        record e7 batchPullRequest,candidateChecks | settle pushed 1 | settle e7 landed | passed 1 |
        journal creating number merging settled checks=passed | branch delete | journal removed |
    """,
    "lost-create": """
        mark queued | github read 7 | record e7 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e7 | branch push | journal creating | github create_batch |
        mark queued e7 | mark queued | github read batch | journal creating number | github read 7 |
        record e7 originalChecks | mark testing e7 | github read batch | journal creating number checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | github read 7 | github protection | github read batch |
        journal creating number checks=passed | record e7 batchPullRequest,candidateChecks,logs | github read 7 |
        record e7 originalChecks | journal creating number merging checks=passed | github merge | github read batch |
        github read 7 | record e7 batchPullRequest,candidateChecks | settle pushed 1 | settle e7 landed | passed 1 |
        journal creating number merging settled checks=passed | branch delete | journal removed |
    """,
    "lost-merge": """
        mark queued | github read 7 | record e7 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e7 | branch push | journal creating | github create_batch |
        journal creating number | journal creating number checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | github read 7 | github protection | github read batch |
        journal creating number checks=passed | record e7 batchPullRequest,candidateChecks,logs | github read 7 |
        record e7 originalChecks | journal creating number merging checks=passed | github merge | mark queued e7 |
        mark queued | github read batch | github read 7 | record e7 batchPullRequest,candidateChecks |
        settle pushed 1 | settle e7 landed | passed 1 | journal creating number merging settled checks=passed |
        branch delete | journal removed |
    """,
    "after-settlement": """
        mark queued | github read 7 | record e7 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e7 | branch push | journal creating | github create_batch |
        journal creating number | journal creating number checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | github read 7 | github protection | github read batch |
        journal creating number checks=passed | record e7 batchPullRequest,candidateChecks,logs | github read 7 |
        record e7 originalChecks | journal creating number merging checks=passed | github merge | github read batch |
        github read 7 | record e7 batchPullRequest,candidateChecks | settle pushed 1 | settle e7 landed | passed 1 |
        journal creating number merging settled checks=passed | branch delete | mark queued | mark queued |
        github read batch | github read 7 | journal creating number merging settled checks=passed | branch delete |
        journal removed |
    """,
    "between-settlements": """
        mark queued | github read 7 | github read 8 | record e7 originalChecks | record e8 originalChecks |
        github protection | journal | drop candidateChecks | drop batchPullRequest | mark testing e7 e8 | branch push |
        journal creating | github create_batch | journal creating number | journal creating number checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | record e8 batchPullRequest,candidateChecks,logs |
        github read 7 | github read 8 | github protection | github read batch | journal creating number checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | record e8 batchPullRequest,candidateChecks,logs |
        github read 7 | github read 8 | record e7 originalChecks | record e8 originalChecks |
        journal creating number merging checks=passed | github merge | github read batch | github read 7 |
        github read 8 | record e7 batchPullRequest,candidateChecks | record e8 batchPullRequest,candidateChecks |
        settle pushed 2 | settle e7 landed | mark queued e8 | resume | mark queued | github read batch |
        github read 7 | github read 8 | record e8 batchPullRequest,candidateChecks | settle pushed 1 |
        settle e8 landed | passed 1 | journal creating number merging settled checks=passed | branch delete |
        journal removed |
    """,
    "lone-failure": """
        mark queued | github read 7 | record e7 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e7 | branch push | journal creating | github create_batch |
        journal creating number | journal creating number rejected checks=failed |
        record e7 batchPullRequest,candidateChecks,logs | github close | branch delete |
        settle e7 failed | journal removed |
    """,
    "bisect": """
        mark queued | github read 7 | github read 8 | record e7 originalChecks | record e8 originalChecks |
        github protection | journal | drop candidateChecks | drop batchPullRequest | mark testing e7 e8 | branch push |
        journal creating | github create_batch | journal creating number | journal creating number rejected checks=failed |
        record e7 batchPullRequest,candidateChecks,logs | record e8 batchPullRequest,candidateChecks,logs |
        github close | branch delete | failed 2 | mark queued e7 e8 | journal removed | github read 7 |
        record e7 originalChecks | github protection | journal | drop candidateChecks | drop batchPullRequest |
        mark testing e7 | branch push | journal creating | github create_batch | journal creating number |
        journal creating number checks=passed | record e7 batchPullRequest,candidateChecks,logs | github read 7 |
        github protection | github read batch | journal creating number checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | github read 7 | record e7 originalChecks |
        journal creating number merging checks=passed | github merge | github read batch | github read 7 |
        record e7 batchPullRequest,candidateChecks | settle pushed 1 | settle e7 landed | passed 1 |
        journal creating number merging settled checks=passed | branch delete | journal removed | github read 8 |
        record e8 originalChecks | github protection | journal | drop candidateChecks | drop batchPullRequest |
        mark testing e8 | branch push | journal creating | github create_batch | journal creating number |
        journal creating number rejected checks=failed | record e8 batchPullRequest,candidateChecks,logs | github close |
        branch delete | settle e8 failed | journal removed |
    """,
    "withdrawn": """
        mark queued | github read 7 | record e7 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e7 | branch push | journal creating | github create_batch |
        journal creating number | journal creating number checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | github read 7 | settle e7 removed | github close |
        branch delete | drop candidateChecks | drop batchPullRequest | journal removed | mark queued e7 |
    """,
    "removed-on-restart": """
        mark queued | github read 7 | github read 8 | record e7 originalChecks | record e8 originalChecks |
        github protection | journal | drop candidateChecks | drop batchPullRequest | mark testing e7 e8 | branch push |
        journal creating | github create_batch | journal creating number | journal creating number checks=waiting |
        record e7 batchPullRequest,candidateChecks,logs | record e8 batchPullRequest,candidateChecks,logs |
        mark queued e7 e8 | settle e7 removed | resume | mark queued | github read batch | github close |
        branch delete | drop candidateChecks | drop batchPullRequest | journal removed | mark queued e7 e8 |
        github read 8 | record e8 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e8 | branch push | journal creating | github create_batch |
        journal creating number | journal creating number checks=passed |
        record e8 batchPullRequest,candidateChecks,logs | github read 8 | github protection | github read batch |
        journal creating number checks=passed | record e8 batchPullRequest,candidateChecks,logs | github read 8 |
        record e8 originalChecks | journal creating number merging checks=passed | github merge | github read batch |
        github read 8 | record e8 batchPullRequest,candidateChecks | settle pushed 1 | settle e8 landed | passed 1 |
        journal creating number merging settled checks=passed | branch delete | journal removed |
    """,
    "combined-failure": """
        mark queued | github read 7 | record e7 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e7 | gate | journal rejected | drop candidateChecks |
        drop batchPullRequest | failed 1 | settle e7 failed | journal removed |
    """,
    "combined-bisect": """
        mark queued | github read 7 | github read 8 | record e7 originalChecks | record e8 originalChecks |
        github protection | journal | drop candidateChecks | drop batchPullRequest | mark testing e7 e8 | gate |
        journal rejected | drop candidateChecks | drop batchPullRequest | failed 2 | mark queued e7 e8 |
        journal removed | github read 7 |
        record e7 originalChecks | github protection | journal | drop candidateChecks | drop batchPullRequest |
        mark testing e7 | gate | journal localPassed | github read 7 | branch push | journal creating localPassed |
        github create_batch | journal creating number localPassed | journal creating number localPassed checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | github read 7 | github protection | github read batch |
        journal creating number localPassed checks=passed | record e7 batchPullRequest,candidateChecks,logs |
        github read 7 | record e7 originalChecks | journal creating number localPassed merging checks=passed |
        github merge | github read batch | github read 7 | record e7 batchPullRequest,candidateChecks |
        settle pushed 1 | settle e7 landed | passed 1 |
        journal creating number localPassed merging settled checks=passed | branch delete | journal removed |
        github read 8 | record e8 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e8 | gate | journal rejected | drop candidateChecks |
        drop batchPullRequest | failed 1 | settle e8 failed | journal removed |
    """,
    "isolation-mismatch": """
        mark queued | github read 7 | record e7 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e7 | mark queued e7 |
    """,
    "stale-receipt": """
        mark queued | github read 7 | record e7 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e7 | gate | journal localPassed | github read 7 | branch push |
        journal creating localPassed | github create_batch | journal creating number localPassed |
        journal creating number localPassed checks=waiting | record e7 batchPullRequest,candidateChecks,logs |
        mark queued e7 | resume | mark queued | github read batch | github read 7 | record e7 originalChecks |
        journal creating number checks=waiting | mark testing e7 | gate |
        journal creating number localPassed checks=waiting | github read 7 | github read batch |
        journal creating number localPassed checks=passed | record e7 batchPullRequest,candidateChecks,logs |
        github read 7 | github protection | github read batch | journal creating number localPassed checks=passed |
        record e7 batchPullRequest,candidateChecks,logs | github read 7 | record e7 originalChecks |
        journal creating number localPassed merging checks=passed | github merge | github read batch | github read 7 |
        record e7 batchPullRequest,candidateChecks | settle pushed 1 | settle e7 landed | passed 1 |
        journal creating number localPassed merging settled checks=passed | branch delete | journal removed |
    """,
    "hosted-only-isolation": """
        mark queued | github read 7 | record e7 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark queued |
    """,
    "unverified-creation": """
        mark queued | github read 7 | record e7 originalChecks | github protection | journal | drop candidateChecks |
        drop batchPullRequest | mark testing e7 | branch push | journal creating | mark queued e7 | resume |
        mark queued | mark queued |
    """,
}


if __name__ == "__main__":
    unittest.main()

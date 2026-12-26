"""Hosted PR queue behavior with real Git objects and a fake GitHub service."""
import contextlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import events, hosted_batches, hosted_validation, merge_queue as mq, pre_push, pull_requests
from test_support.hosted_batches import HostedProject
from test_support.queue import run


class HostedBatches(HostedProject):
    def test_passing_hosted_batch_lands_once_without_local_gate(self):
        self.hosted()
        entries = [self.queue(self.pull(7, "one.txt")), self.queue(self.pull(8, "two.txt"))]
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), 0)
        self.assertEqual(len(self.github.merges), 1)
        self.assertEqual(self.github.merges, self.github.created)
        self.assertEqual(set(self.candidate_verdicts), set(self.github.merges))
        for identifier in entries:
            entry = self.state(identifier)
            self.assertEqual(entry["state"], "landed")
            self.assertEqual(entry["candidateChecks"]["revision"], self.github.merges[0])
            self.assertEqual(entry["batchPullRequest"], 100)
            parents = run(self.repo, "git", "rev-list", "--parents", "-n", "1", entry["landedAs"]).split()
            self.assertEqual(parents[-1], entry["tip"])
        self.assertEqual(run(self.repo, "git", "ls-remote", "origin", "refs/heads/queuekeeper/batch/*"), "")
        self.assertFalse(hosted_batches.active(mq.Queue(self.repo)))
        self.assertEqual({"one.txt", "two.txt"} & self.main_files(), {"one.txt", "two.txt"})

    def test_batch_failure_isolates_changes_that_pass_on_their_own(self):
        self.hosted()
        first, second = self.pull(7, "one.txt"), self.pull(8, "two.txt")
        entries = [self.queue(first), self.queue(second)]
        def verdict(head):
            files = set(run(self.repo, "git", "ls-tree", "--name-only", head).split())
            return "failure" if {"one.txt", "two.txt"} <= files else "success"
        self.verdict = verdict
        with contextlib.redirect_stdout(io.StringIO()): self.work()
        self.assertEqual(self.state(entries[0])["state"], "landed")
        self.assertEqual(self.state(entries[1])["state"], "failed")
        self.assertEqual(len(self.github.created), 3)
        self.assertEqual(len(self.github.merges), 1)
        self.assertNotEqual(self.github.merges[0], self.github.created[0])
        self.assertNotIn("two.txt", self.main_files())
        self.assertEqual(self.gates(), 0)

    def test_lost_create_reply_finds_the_same_batch_pull_request(self):
        self.hosted()
        entry = self.queue(self.pull(7, "one.txt"))
        self.github.lost_create_reply = True
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(entry)["state"], "landed")
        self.assertEqual(len(self.github.created), 1)
        self.assertEqual(self.github.merges, self.github.created)

    def test_lost_merge_reply_reconciles_without_a_second_merge(self):
        self.hosted()
        entry = self.queue(self.pull(7, "one.txt"))
        self.github.lost_reply = True
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(entry)["state"], "landed")
        self.assertEqual(len(self.github.merges), 1)
        self.assertEqual(len(self.github.created), 1)

    def test_divergent_merge_is_never_reported_as_landed(self):
        self.hosted()
        entry = self.queue(self.pull(7, "one.txt"))
        self.github.divergent_merge = True
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 1)
        self.assertEqual(self.state(entry)["state"], "queued")
        self.assertIn("differs from the authorized hosted candidate", mq.Queue(self.repo).held())
        self.assertTrue(hosted_batches.active(mq.Queue(self.repo)))

    def test_pending_candidate_holds_then_resumes_the_same_candidate(self):
        self.hosted()
        entry = self.queue(self.pull(7, "one.txt"))
        self.verdict = "cancelled"
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 1)
        self.assertEqual(self.github.merges, [])
        self.assertEqual(len(self.github.created), 1)
        self.assertTrue(hosted_batches.active(mq.Queue(self.repo)))
        mq.Queue(self.repo).hold_file.unlink()
        self.verdict = "success"
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(entry)["state"], "landed")
        self.assertEqual(self.github.merges, self.github.created)

    def test_new_arrival_does_not_change_a_pending_batch(self):
        self.hosted()
        first = self.queue(self.pull(7, "one.txt"))
        self.verdict = "cancelled"
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 1)
        first_candidate = self.github.created[0]
        second = self.queue(self.pull(8, "two.txt"))
        mq.Queue(self.repo).hold_file.unlink()
        self.verdict = "success"
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(first)["candidateChecks"]["revision"], first_candidate)
        self.assertEqual(self.state(first)["state"], "landed")
        self.assertEqual(self.state(second)["state"], "landed")
        self.assertEqual(len(self.github.created), 2)
        self.assertEqual(self.github.merges, self.github.created)

    def test_removing_all_entries_retires_a_pending_batch_on_resume(self):
        self.hosted()
        entry = self.queue(self.pull(7, "one.txt"))
        self.verdict = "cancelled"
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 1)
        queue = mq.Queue(self.repo)
        queue.settle(self.state(entry), mq.REMOVED, removedWhy="withdrawn")
        queue.hold_file.unlink()
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertFalse(hosted_batches.active(queue))
        self.assertEqual(run(self.repo, "git", "ls-remote", "origin", "refs/heads/queuekeeper/batch/*"), "")
        self.assertEqual(self.github.merges, [])

    def test_moved_base_rebuilds_and_validates_a_new_candidate(self):
        self.hosted()
        entry = self.queue(self.pull(7, "one.txt"))
        before = run(self.repo, "git", "rev-parse", "origin/main")
        def drift(head):
            if len(self.candidate_verdicts) == 1:
                tree = run(self.repo, "git", "rev-parse", f"{before}^{{tree}}")
                newer = run(self.repo, "git", "commit-tree", tree, "-p", before, "-m", "main moves")
                run(self.repo, "git", "push", "-q", "origin", f"{newer}:refs/heads/main")
            return "success"
        self.verdict = drift
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(entry)["state"], "landed")
        self.assertEqual(len(self.github.created), 2)
        self.assertEqual(self.github.merges, [self.github.created[1]])
        self.assertNotEqual(*self.github.created)

    def test_head_change_after_candidate_checks_withdraws_original(self):
        self.hosted()
        entry = self.queue(self.pull(7, "one.txt"))
        def drift(head):
            self.github.originals[7] = "f" * 40
            return "success"
        self.verdict = drift
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(entry)["state"], "removed")
        self.assertEqual(self.github.merges, [])
        self.assertFalse(hosted_batches.active(mq.Queue(self.repo)))

    def test_label_removed_during_validation_retires_batch(self):
        self.hosted()
        entry = self.queue(self.pull(7, "one.txt"))
        def withdrawn(head):
            self.github.labels[7] = []
            return "success"
        self.verdict = withdrawn
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(entry)["state"], "removed")
        self.assertEqual(self.github.merges, [])
        self.assertFalse(hosted_batches.active(mq.Queue(self.repo)))

    def test_externally_edited_candidate_holds_without_merging(self):
        self.hosted()
        original = self.pull(7, "one.txt")
        entry = self.queue(original)
        def edited(head):
            request = self.github.requests[100]
            branch = request["head"]["ref"]
            run(self.repo, "git", "push", "-q", "--force", "origin", f"{original['head']}:refs/heads/{branch}")
            request["head"]["sha"] = original["head"]
            return "success"
        self.verdict = edited
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 1)
        self.assertEqual(self.state(entry)["state"], "queued")
        self.assertEqual(self.github.merges, [])
        self.assertIn("unexpected identity or head", mq.Queue(self.repo).held())

    def test_combined_runs_local_and_hosted_on_the_same_candidate(self):
        self.hosted("combined")
        entry = self.queue(self.pull(7, "one.txt"))
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.state(entry)["state"], "landed")
        self.assertEqual(self.github.merges, self.github.created)

    def test_a_combined_batch_whose_approval_lapses_while_gated_is_not_published(self):
        self.hosted("combined")
        entry = self.queue(self.pull(7, "one.txt"))
        gate = mq.HostedOperations.gate

        def lapsing(operations, head):
            self.github.approvals[7] = (False, "pull request 7 was pushed after its queue label was added")
            return gate(operations, head)
        with patch.object(mq.HostedOperations, "gate", lapsing), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.state(entry)["state"], "removed")
        self.assertEqual((self.github.created, self.github.merges), ([], []))
        self.assertFalse(hosted_batches.active(mq.Queue(self.repo)))
        self.assertEqual(run(self.repo, "git", "ls-remote", "origin", "refs/heads/queuekeeper/batch/*"), "")

    def pre_push_hook(self, status, covered=False):
        """A combined batch of one, queued, then a hook that exits with status when the queue runs it, and marks
        that it ran."""
        self.hosted("combined")
        if covered:
            config = self.config()
            config["queue"] = {**config.get("queue", {}), "hookCoveredBy": {"gate": "all the hook runs"}}
            self.publish(config, "The gate covers the hook")
        entry = self.queue(self.pull(7, "one.txt"))
        hook = self.repo / ".git/hooks/pre-push"
        hook.write_text(f'#!/bin/sh\n[ -n "${pre_push.QUEUE_VARIABLE}" ] || exit 0\n'
                        f'touch "{self.base}/hook-ran"\nexit {status}\n')
        host_isolation.executable(hook)
        return entry

    def test_a_combined_batch_that_fails_the_pre_push_hook_is_sent_back_unpublished(self):
        entry = self.pre_push_hook(1)
        with contextlib.redirect_stdout(io.StringIO()): self.work()
        self.assertEqual(self.state(entry)["state"], "failed")
        self.assertEqual(self.github.created, [])
        self.assertTrue(self.state(entry)["log"].endswith("-pre-push.log"))

    def test_a_pre_push_hook_with_no_verdict_holds_and_says_it_was_the_hook(self):
        entry = self.pre_push_hook(mq.resources.BUSY)
        with patch.object(mq, "CLEARING_WAITS", ()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 1)
        self.assertEqual(self.state(entry)["state"], "queued")
        self.assertIn("combined local pre-push hook gave no verdict", mq.Queue(self.repo).held())
        self.assertEqual(self.github.created, [])

    def test_a_pre_push_hook_the_gate_covers_is_not_run(self):
        entry = self.pre_push_hook(1, covered=True)
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(entry)["state"], "landed")
        self.assertFalse((self.base / "hook-ran").exists())

    def test_a_resumed_merge_is_settled_from_a_checkout_at_the_candidate(self):
        self.hosted()
        entry = self.queue(self.pull(7, "one.txt"))
        base = run(self.repo, "git", "rev-parse", "origin/main")
        self.github.lost_reply = True
        with patch.object(mq, "CLEARING_WAITS", ()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 1)
        queue = mq.Queue(self.repo)
        run(queue.checkout, "git", "checkout", "-q", "--detach", base)
        queue.hold_file.unlink()
        heads, settle = [], mq.Worker.settle_pushed

        def settled(worker, *args, **kwargs):
            heads.append(worker.head())
            return settle(worker, *args, **kwargs)
        with patch.object(mq.Worker, "settle_pushed", settled), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(entry)["state"], "landed")
        self.assertEqual(heads, self.github.merges)

    def test_a_lone_hosted_failure_ends_the_bisect_for_the_entries_behind_it(self):
        self.hosted()
        entries = [self.queue(self.pull(number, f"{number}.txt")) for number in (7, 8, 9)]
        self.verdict = lambda head: "failure" if "7.txt" in run(
            self.repo, "git", "ls-tree", "--name-only", head).split() else "success"
        with contextlib.redirect_stdout(io.StringIO()): self.work()
        self.assertEqual([self.state(entry)["state"] for entry in entries], ["failed", "landed", "landed"])
        # All three, then 7 alone, then 8 and 9 together.
        self.assertEqual(len(self.github.created), 3)

    def test_a_resumed_batch_counts_by_its_own_journal_whether_it_was_alone(self):
        self.hosted()
        entry = self.queue(self.pull(7, "one.txt"))
        self.verdict = "cancelled"
        with patch.object(mq, "CLEARING_WAITS", ()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 1)
        mq.Queue(self.repo).hold_file.unlink()
        self.verdict = "success"
        worker = mq.Worker(mq.Queue(self.repo))
        # What choose leaves when a later entry qk land --front put first: alone, during a bisect.
        worker.limit, worker.suspects, worker.alone = 1, 3, True
        base = run(self.repo, "git", "rev-parse", "origin/main")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(worker.hosted_round([], base, mq.config_at(self.repo, base)))
        self.assertEqual(self.state(entry)["state"], "landed")
        self.assertEqual((worker.alone, worker.limit, worker.suspects), (False, 2, 2))


class Died(BaseException):
    """The worker's process ends: nothing it would do about an error of its own runs."""


class FailureOutlivesTheWorker(HostedProject):
    """A failed candidate's verdict is settled once, whenever the worker dies between the result and the settlement
    (vocaro/queuekeeper#594)."""
    def points(self, *settling):
        """{where the worker dies: (owner, function, the calls that count, whether the call is made first)}, in the
        order a failure passes them, the last ones settling the entries."""
        def journal(path, *args, **kwargs): return path.name == hosted_batches.JOURNAL
        def branch(root, *words): return words[0] == "push" and words[-1].startswith(":refs/heads/queuekeeper/batch/")
        def evidence(queue, entry, **fields): return "candidateChecks" in fields
        return {"before the entries have the evidence": (mq.Queue, "record", evidence, False),
                "before the batch is closed": (self.github, "close", lambda number: True, False),
                "after the batch is closed": (self.github, "close", lambda number: True, True),
                "after its branch is deleted": (pull_requests, "git", branch, True),
                **dict(settling),
                "before the journal is removed": (Path, "unlink", journal, False)}

    def die(self, owner, name, counts=lambda *args, **kwargs: True, after=False):
        """Run the queue until the first call of owner.name that counts, and end its worker there."""
        real = getattr(owner, name)

        def dying(*args, **kwargs):
            if not counts(*args, **kwargs): return real(*args, **kwargs)
            if after: real(*args, **kwargs)
            raise Died
        with patch.object(owner, name, dying), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(Died):
            self.work()

    def restart(self):
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertFalse(hosted_batches.active(mq.Queue(self.repo)))
        self.assertEqual(run(self.repo, "git", "ls-remote", "origin", "refs/heads/queuekeeper/batch/*"), "")

    def failures(self, entry):
        return [event for event in events.read(mq.Queue(self.repo).directory, None, ())
                if event["kind"] == "entry.failed" and event.get("entry") == entry]

    def test_a_lone_failure_is_settled_once_without_publishing_again(self):
        self.hosted()
        self.verdict = "failure"
        settling = [("before the entry is settled", (mq.Queue, "settle", lambda *args, **kwargs: True, False)),
                    ("after the entry is settled", (mq.Queue, "settle", lambda *args, **kwargs: True, True))]
        for number, (point, how) in enumerate(self.points(*settling).items(), 7):
            with self.subTest(point):
                entry = self.queue(self.pull(number, f"{number}.txt"))
                created, checked = len(self.github.created), len(self.candidate_verdicts)
                self.die(*how)
                self.restart()
                state = self.state(entry)
                self.assertEqual(state["state"], "failed")
                self.assertEqual(state["why"], "hosted batch checks failed: Candidate CI: failure")
                self.assertEqual(state["candidateChecks"]["verdict"], "failed")
                self.assertIn('"verdict": "failed"', Path(state["log"]).read_text())
                self.assertEqual(len(self.github.created) - created, 1)
                self.assertEqual(len(self.candidate_verdicts) - checked, 1)
                self.assertEqual(len(self.failures(entry)), 1)
        self.assertEqual(self.github.merges, [])

    def test_a_failure_together_is_split_without_publishing_it_again(self):
        self.hosted()

        def verdict(head):
            names = set(run(self.repo, "git", "ls-tree", "--name-only", head).split())
            return "failure" if any({f"{number}.txt", f"{number + 1}.txt"} <= names for number in range(10, 90, 10)) \
                else "success"
        self.verdict = verdict
        settling = [("before the split", (mq.Worker, "failed", lambda *args, **kwargs: True, False)),
                    ("after the split", (mq.Worker, "failed", lambda *args, **kwargs: True, True))]
        for number, (point, how) in zip(range(10, 90, 10), self.points(*settling).items()):
            with self.subTest(point):
                entries = [self.queue(self.pull(each, f"{each}.txt")) for each in (number, number + 1)]
                created = len(self.github.created)
                self.die(*how)
                self.assertEqual(len(self.github.created) - created, 1)
                self.restart()
                self.assertEqual([self.state(entry)["state"] for entry in entries], ["landed", "failed"])
                # Both together, then each alone.
                self.assertEqual(len(self.github.created) - created, 3)

    def test_a_failed_local_gate_is_not_run_again(self):
        self.hosted("combined")
        entry = self.queue(self.pull(7, "bad.txt"))
        self.die(mq.Queue, "settle")
        self.assertEqual(self.gates(), 1)
        self.restart()
        self.assertEqual(self.state(entry)["state"], "failed")
        self.assertIn("the queue's lanes fail on this commit", self.state(entry)["why"])
        self.assertTrue(Path(self.state(entry)["log"]).is_file())
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.github.created, [])

    def test_a_failure_whose_branch_was_not_deleted_is_kept_for_the_next_try(self):
        self.hosted()
        self.verdict = "failure"
        entry, lost, git = self.queue(self.pull(7, "one.txt")), [], pull_requests.git

        def losing(root, *words):
            if words[0] == "push" and words[-1].startswith(":") and not lost:
                lost.append(words)
                return 1, "", "lost the connection"
            return git(root, *words)
        with patch.object(pull_requests, "git", losing): self.restart()
        self.assertEqual(self.state(entry)["state"], "failed")
        self.assertEqual((len(lost), len(self.github.created), len(self.candidate_verdicts)), (1, 1, 1))

    def test_an_original_whose_label_does_not_approve_its_head_is_not_published(self):
        self.hosted()
        entry = self.queue(self.pull(7, "one.txt"))
        self.github.approvals[7] = (False, "pull request 7 was pushed after its queue label was added")
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(entry)["state"], "removed")
        self.assertIn("pushed after its queue label", self.state(entry)["removedWhy"])
        self.assertEqual((self.github.created, self.github.merges), ([], []))
        entry = self.queue(self.pull(8, "two.txt"))
        self.github.approvals[8] = (None, "gh could not say")
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 1)
        self.assertEqual(self.state(entry)["state"], "queued")
        self.assertEqual((self.github.created, self.github.merges), ([], []))

    def test_a_recorded_failure_that_no_longer_fits_sends_no_entry_back(self):
        self.hosted()

        def moved():
            run(self.repo, "git", "push", "-q", "origin",
                f"{self.commit('moved', 'main-moves')}:refs/heads/main")

        for number, (name, change, expected) in enumerate((
                ("main moved", lambda entry: moved(), "landed"),
                ("the pull request has a new head",
                 lambda entry: self.github.originals.update({entry["pullRequest"]["number"]: "f" * 40}), "removed"),
                ("the label was removed",
                 lambda entry: self.github.labels.update({entry["pullRequest"]["number"]: []}), "removed"),
                ("the entry was withdrawn",
                 lambda entry: mq.Queue(self.repo).settle(entry, mq.REMOVED, removedWhy="withdrawn"), "removed")), 1):
            with self.subTest(name):
                first, second = (self.queue(self.pull(number * 10 + each, f"{number}{each}.txt")) for each in (0, 1))
                self.verdict = "failure"
                created = len(self.github.created)
                self.die(mq.Worker, "failed")
                change(self.state(first))
                self.verdict = "success"
                self.restart()
                self.assertEqual([self.state(entry)["state"] for entry in (first, second)], [expected, "landed"])
                self.assertEqual(self.failures(first) + self.failures(second), [])
                # The failed candidate, then one new one of what still waited: a split would have made two.
                self.assertEqual(len(self.github.created) - created, 2)
                self.assertEqual(self.github.merges[-1], self.github.created[-1])

    def test_a_lone_recorded_failure_on_an_older_main_is_checked_again(self):
        self.hosted()
        self.verdict = "failure"
        entry = self.queue(self.pull(7, "one.txt"))
        self.die(mq.Queue, "settle")
        run(self.repo, "git", "push", "-q", "origin", f"{self.commit('moved', 'main-moves')}:refs/heads/main")
        self.verdict = "success"
        self.restart()
        self.assertEqual(self.state(entry)["state"], "landed")
        self.assertEqual(self.failures(entry), [])
        self.assertEqual(self.github.merges, self.github.created[1:])

    def test_a_recorded_failure_ends_a_bisect_only_if_its_own_batch_was_in_it(self):
        self.hosted()
        self.verdict = "failure"
        for number, alone, left in ((7, False, (None, 0)), (8, True, (1, 3))):
            with self.subTest(alone=alone):
                entry = self.queue(self.pull(number, f"{number}.txt"))
                self.die(mq.Queue, "settle")
                queue = mq.Queue(self.repo)
                batch = hosted_batches.read(queue)
                hosted_batches.save(queue, {**batch, "alone": alone})
                worker = mq.Worker(queue)
                worker.limit, worker.suspects, worker.alone = 1, 3, not alone
                base = run(self.repo, "git", "rev-parse", "origin/main")
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertTrue(worker.hosted_round([], base, mq.config_at(self.repo, base)))
                self.assertEqual(self.state(entry)["state"], "failed")
                self.assertEqual((worker.limit, worker.suspects), left)


class Protection(unittest.TestCase):
    def test_merge_api_targets_origin_and_requires_exact_head_with_merge_method(self):
        head = "a" * 40
        with patch.object(pull_requests, "git", return_value=(0, "https://github.com/o/r.git", "")), \
                patch.object(pull_requests, "run", return_value=(0, json.dumps({"merged": True}), "")) as run_api:
            github = hosted_batches.GitHub("root")
            github.merge(42, head)
        command, root = run_api.call_args.args
        self.assertEqual(root, "root")
        self.assertEqual(command, ["gh", "api", "--hostname", "github.com", "--method", "PUT",
                                   "repos/o/r/pulls/42/merge", "-f", f"sha={head}", "-f", "merge_method=merge"])

    def test_strict_candidate_context_and_non_bypassed_provider_required(self):
        github = object.__new__(hosted_batches.GitHub)
        required = (hosted_validation.RequiredCheck("Candidate CI", 123),)
        check = {"context": "Candidate CI", "app_id": 123}
        protection = {"required_status_checks": {"strict": True, "checks": [check]},
                      "enforce_admins": {"enabled": True}}
        responses = {"": {"allow_merge_commit": True}, "/branches/main/protection": protection,
                     "/rules/branches/main": []}
        with patch.object(github, "api", side_effect=lambda path="", **kwargs: responses[path]):
            github.protection(required)
            check["app_id"] = -1
            with self.assertRaisesRegex(mq.Hold, "GitHub App IDs"):
                github.protection(required)
            check["app_id"] = 123
            protection["required_status_checks"]["strict"] = False
            with self.assertRaisesRegex(mq.Hold, "strict up-to-date"):
                github.protection(required)

    def test_ruleset_with_no_bypass_can_supply_strict_checks(self):
        github = object.__new__(hosted_batches.GitHub)
        required = (hosted_validation.RequiredCheck("Candidate CI", 123),)
        ruleset = {"enforcement": "active", "bypass_actors": []}
        responses = {"": {"allow_merge_commit": True}, "/branches/main/protection": None,
                     "/rules/branches/main": [{"type": "required_status_checks", "ruleset_id": 1, "parameters": {
                         "required_status_checks": [{"context": "Candidate CI", "integration_id": 123}],
                         "strict_required_status_checks_policy": True}}],
                     "/rulesets/1?includes_parents=true": ruleset}
        with patch.object(github, "api", side_effect=lambda path="", **kwargs: responses[path]):
            github.protection(required)
            ruleset["bypass_actors"] = [{"actor_id": 5}]
            with self.assertRaisesRegex(mq.Hold, "no bypass"):
                github.protection(required)
            ruleset["current_user_can_bypass"] = "never"
            github.protection(required)

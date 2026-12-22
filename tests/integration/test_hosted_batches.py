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
from queuekeeper import hosted_batches, hosted_validation, merge_queue as mq, pull_requests
from test_support.pull_request_queue import PullRequestProject
from test_support.queue import run


class FakeGitHub:
    repository = "o/r"

    def __init__(self, project):
        self.project = project
        self.requests = {}
        self.originals = {}
        self.labels = {}
        self.merges = []
        self.created = []
        self.lost_reply = False
        self.lost_create_reply = False
        self.divergent_merge = False

    def protection(self, required):
        assert required == (hosted_validation.RequiredCheck("Candidate CI", 123),)

    def request(self, number):
        if number in self.requests:
            return dict(self.requests[number])
        original = self.originals[number]
        merged = mq.git(self.project.repo, "merge-base", "--is-ancestor", original, "origin/main").returncode == 0
        return {"head": {"sha": original}, "base": {"ref": "main", "repo": {"full_name": self.repository}},
                "labels": self.labels.get(number, [{"name": "queue"}]), "draft": False,
                "merged": merged, "state": "closed" if merged else "open"}

    def find_batch(self, branch):
        return [dict(request) for request in self.requests.values() if request["head"]["ref"] == branch]

    def create_batch(self, batch):
        number = 100 + len(self.requests)
        request = {"number": number, "head": {"ref": batch["branch"], "sha": batch["head"],
                                              "repo": {"full_name": self.repository}},
                   "base": {"ref": "main", "repo": {"full_name": self.repository}},
                   "body": hosted_batches.marker(batch), "state": "open", "merged": False}
        self.requests[number] = request
        self.created.append(batch["head"])
        if self.lost_create_reply:
            self.lost_create_reply = False
            raise mq.Hold(mq.CLEARS, "lost create reply")
        return dict(request)

    def merge(self, number, head):
        request = self.requests[number]
        assert request["state"] == "open" and request["head"]["sha"] == head
        repo = self.project.repo
        run(repo, "git", "fetch", "-q", "origin", f"refs/heads/{request['head']['ref']}")
        base = run(repo, "git", "rev-parse", "origin/main")
        tree = run(repo, "git", "rev-parse", f"{base if self.divergent_merge else head}^{{tree}}")
        merge = run(repo, "git", "commit-tree", tree, "-p", base, "-p", head, "-m", f"Merge batch #{number}")
        run(repo, "git", "push", "-q", "origin", f"{merge}:refs/heads/main")
        request.update(state="closed", merged=True, merge_commit_sha=merge)
        self.merges.append(head)
        if self.lost_reply:
            self.lost_reply = False
            raise mq.Hold(mq.CLEARS, "lost merge reply")
        return {"merged": True, "sha": merge}

    def close(self, number):
        self.requests[number]["state"] = "closed"
        return dict(self.requests[number])


class HostedBatches(PullRequestProject):
    def setUp(self):
        super().setUp()
        self.github = FakeGitHub(self)
        self.enterContext(patch.object(hosted_batches, "GitHub", return_value=self.github))
        self.enterContext(patch.object(mq, "pause"))
        self.verdict = "success"
        self.candidate_verdicts = []
        self.enterContext(patch.object(hosted_validation, "validate", side_effect=self.validate))

    def hosted(self, mode="hosted"):
        config = self.config()
        config["pullRequests"] = {"validation": mode, "originalChecks": [{"name": "Original CI", "appId": 123}],
                                  "candidateChecks": [{"name": "Candidate CI", "appId": 123}]}
        if mode == "hosted":
            config["lanes"] = {}
        self.publish(config, "Use GitHub validation")

    def pull(self, number, *args, **kwargs):
        request = super().pull(number, *args, **kwargs)
        self.github.originals[number] = request["head"]
        return request

    def validate(self, root, head, required):
        check, = required
        conclusion = "success"
        if check.name == "Candidate CI":
            self.candidate_verdicts.append(head)
            conclusion = self.verdict(head) if callable(self.verdict) else self.verdict
        return hosted_validation.evaluate(head, required, [{"id": 1, "name": check.name, "head_sha": head,
            "app": {"id": check.app_id}, "status": "completed", "conclusion": conclusion}])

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

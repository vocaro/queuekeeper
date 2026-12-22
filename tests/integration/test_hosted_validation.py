"""Hosted check verdicts are tied to the configured GitHub App and exact commit."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import hosted_validation as hosted, pull_requests


class HostedValidation(unittest.TestCase):
    head = "a" * 40
    required = (hosted.RequiredCheck("CI", 123), hosted.RequiredCheck("Review", 456))

    def setUp(self):
        self.enterContext(patch.object(pull_requests, "git", return_value=(0, "https://github.com/o/r.git", "")))

    def run_record(self, identifier, name="CI", app=123, **fields):
        return {"id": identifier, "head_sha": self.head, "name": name, "app": {"id": app},
                "status": "completed", "conclusion": "success", **fields}

    def validate(self, *runs):
        pages = [{"total_count": len(runs), "check_runs": [run]} for run in runs]
        if not pages:
            pages = [{"total_count": 0, "check_runs": []}]
        with patch.object(pull_requests, "run", return_value=(0, json.dumps(pages), "")) as gh:
            result = hosted.validate("root", self.head, self.required)
        command, root = gh.call_args.args
        self.assertEqual(root, "root")
        self.assertIn("--paginate", command)
        self.assertIn(f"repos/o/r/commits/{self.head}/check-runs?filter=all&per_page=100", command)
        return result

    def test_requires_each_named_provider_on_exact_revision(self):
        ci = self.run_record(1)
        self.assertEqual(self.validate(ci, self.run_record(2, "Review", 123)).verdict, "waiting")
        self.assertEqual(self.validate(ci, self.run_record(2, "Review", 456, head_sha="b" * 40)).verdict,
                         "waiting")
        review = self.run_record(3, "Review", 456)
        unrelated = self.run_record(4, "Informational", 123, conclusion="failure")
        result = self.validate(ci, review, unrelated)
        self.assertEqual(result.verdict, "passed")
        self.assertEqual([check.run_id for check in result.checks], [1, 3])

    def test_failed_and_inconclusive_checks_have_distinct_verdicts(self):
        review = self.run_record(3, "Review", 456)
        self.assertEqual(self.validate(self.run_record(1, conclusion="failure"), review).verdict, "failed")
        self.assertEqual(self.validate(self.run_record(1, conclusion="failure")).verdict, "failed")
        for conclusion in (None, "cancelled", "timed_out", "skipped", "neutral", "action_required", "stale"):
            with self.subTest(conclusion=conclusion):
                self.assertEqual(self.validate(self.run_record(1, conclusion=conclusion), review).verdict,
                                 "waiting")
        self.assertEqual(self.validate(self.run_record(1, status="in_progress"), review).verdict, "waiting")

    def test_old_success_does_not_authorize_a_pending_or_failed_rerun(self):
        review = self.run_record(3, "Review", 456)
        old = self.run_record(1)
        pending = self.run_record(2, status="queued", conclusion=None)
        self.assertEqual(self.validate(pending, review, old).verdict, "waiting")
        failure = self.run_record(2, conclusion="failure")
        self.assertEqual(self.validate(failure, old, review).verdict, "failed")
        self.assertEqual(self.validate(failure, self.run_record(4), review).verdict, "passed")

    def test_unavailable_or_incomplete_listing_does_not_pass(self):
        for response in ((1, "", "network unavailable"), (0, "not json", ""),
                         (0, json.dumps([{"total_count": 4, "check_runs": [self.run_record(1)]}]), "")):
            with self.subTest(response=response), patch.object(pull_requests, "run", return_value=response):
                result = hosted.validate("root", self.head, self.required)
                self.assertEqual(result.verdict, "waiting")
                self.assertIn("GitHub", result.checks[0].reason)

    def test_empty_contract_or_noncommit_ref_cannot_authorize_a_merge(self):
        with patch.object(pull_requests, "run") as gh:
            result = hosted.validate("root", "main", self.required)
            self.assertEqual(result.verdict, "waiting")
            gh.assert_not_called()
        self.assertEqual(hosted.evaluate(self.head, (), []).verdict, "waiting")

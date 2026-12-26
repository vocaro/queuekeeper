"""A pull-request-queue project that validates its batches on a fake GitHub, with real Git objects."""
from unittest.mock import patch

import host_isolation  # noqa: F401 -- first, before importing Queuekeeper
from queuekeeper import hosted_batches, hosted_validation, merge_queue as mq
from test_support.pull_request_queue import PullRequestProject
from test_support.queue import run

USES = ()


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
        # What GitHub's records say of an original's approval at its head, unless a test says otherwise.
        self.approvals = {}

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

    def approval(self, number, original, label):
        return self.approvals.get(number, (True, None))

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


class HostedProject(PullRequestProject):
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

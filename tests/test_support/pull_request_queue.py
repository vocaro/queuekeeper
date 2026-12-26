"""Shared fixtures for local and hosted pull-request queue tests."""
import contextlib
from unittest.mock import patch

import host_isolation  # noqa: F401 -- first, before importing Queuekeeper
from queuekeeper import merge_queue as mq, pull_requests
from test_support.queue import Fixture, run

USES = ()


class PullRequestProject(Fixture):
    """A pull-request-queue project, and pull requests pushed as GitHub keeps them."""

    def setUp(self):
        super().setUp()
        config = self.config()
        config["integration"] = "pull-request-queue"
        self.publish(config, "Land labeled pull requests through the queue")
        # GitHub still approves each pull request when its batch passes, unless a test says otherwise; gh is never
        # asked for real here.
        approved = patch.object(pull_requests, "recheck", return_value=(True, None))
        approved.start()
        self.addCleanup(approved.stop)
        # Each queuekeeper/gate status the queue would post on a pull request's head: (head, state, description).
        self.statuses = []
        self.voices = []

        def post(root, sha, lane, state, description, say=None, context=pull_requests.CONTEXT):
            self.statuses.append((sha, context.format(lane), state, description))
            self.voices.append(say)
            return True
        posted = patch.object(pull_requests, "post", post)
        posted.start()
        self.addCleanup(posted.stop)

    def pull(self, number, name, start="origin/main", content="x"):
        """A pull request's head, pushed as GitHub keeps it, and what qk land --pr would queue it with."""
        head = self.commit(name, f"feature-{number}", content=content, start=start)
        run(self.repo, "git", "push", "-q", "-f", "origin", f"{head}:refs/pull/{number}/head")
        return {"number": number, "head": head, "title": f"Add {name}", "headRefName": f"feature-{number}",
                "url": f"https://github.com/o/r/pull/{number}", "label": "queue"}

    def queue(self, request, checked=True):
        unchecked = patch.object(mq, "check") if not checked else contextlib.nullcontext()
        with patch.object(mq.Queue, "start"), patch("builtins.print"), unchecked:
            mq.add(self.repo, request["head"], pull_request=request)
        return next(entry["id"] for entry in reversed(mq.Queue(self.repo).all())
                    if entry["branch"] == f"pull/{request['number']}")

    def parents(self, commit):
        return run(self.repo, "git", "rev-list", "--parents", "-n", "1", commit).split()[1:]

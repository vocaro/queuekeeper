"""RemoteRoundReuseTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). A merge-queue round whose
lanes another Mac ran leaves none of them for the next round to reuse (vocaro/queuekeeper#671)."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import merge_queue
import host_isolation  # noqa: F401
from test_support import apple_host  # noqa: F401
from test_support import farm as farm_fixture
from test_support.remote_farm import RemoteCase, commit_all, git

# Shard these individually, as the fake-farm dispatch tests of test_remote are.
shard_by = "test"


class RemoteRoundReuseTests(RemoteCase):
    def test_only_a_lane_that_ran_on_this_mac_is_left_for_the_next_round(self):
        base = self.project.parent
        lane = {"command": [sys.executable, "-c", "print('Ran 2 tests')"], "resource": "heavy"}
        unmeasured = {"command": [sys.executable, "-c", "print('Ran 2 tests'); raise SystemExit(3)"], "resource": "heavy"}
        probe = ["/bin/echo", "the same"]
        (self.project / "queuekeeper.json").write_text(json.dumps({
            "schemaVersion": 1, "name": "Example", "lanes": {"gate": lane, "integration": unmeasured},
            "queue": {"lanes": ["gate", "integration"], "reuseGate": {"gate": probe, "integration": probe}}}))
        commit_all(self.project)
        git(self.project, "branch", "-M", "main")
        git(self.project, "config", "user.name", "Test")
        git(self.project, "config", "user.email", "test@example.com")
        origin = base / "origin.git"
        git(self.project, "clone", "-q", "--bare", ".", str(origin))
        git(self.project, "remote", "add", "origin", str(origin))
        git(self.project, "switch", "-q", "-c", "feature")
        (self.project / "feature").touch()
        commit_all(self.project)
        git(self.project, "switch", "-q", "main")
        with patch.dict(os.environ, {"QUEUEKEEPER_ROOT": str(self.toolkit)}), \
                patch.object(merge_queue.Queue, "start"), patch.object(merge_queue.Worker, "settle", return_value=None), \
                contextlib.redirect_stdout(StringIO()) as said:
            entry = merge_queue.add(self.project, "feature")
            queue = merge_queue.Queue(self.project)
            worker = merge_queue.Worker(queue)
            with self.busy_here(): self.assertTrue(worker.round(), said.getvalue())
            self.assertEqual(worker.ran_on, "fake", said.getvalue())
            self.assertIn("gate exited 0 on fake", said.getvalue())
            self.assertIsNotNone(worker.round_account)
            self.assertIsNone(queue.round_passes(), said.getvalue())
            # The control: the same round on this Mac leaves the pass.
            with farm_fixture.only(): self.assertTrue(worker.round(), said.getvalue())
            self.assertIsNone(worker.ran_on, said.getvalue())
            self.assertEqual(list(queue.round_passes()["lanes"]), ["gate"], said.getvalue())
            self.assertEqual(queue.read(entry)["state"], merge_queue.QUEUED)

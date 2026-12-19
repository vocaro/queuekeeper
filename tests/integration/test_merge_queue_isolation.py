"""Isolation is mandatory before submission checks, and again on a worker's actual batch."""
import contextlib
from io import StringIO
import json
from unittest.mock import patch

import host_isolation  # noqa: F401
from queuekeeper import cli, isolation, merge_queue as mq, plugins
from test_support.queue import Fixture, run

VM = {"kind": "clean-vm", "profile": "cli-v1"}
USER = {"kind": "clean-user", "profile": "cli-v1"}


class Landing(Fixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(mq, "login_warning", return_value=None))
        self.enterContext(patch.object(isolation.offload_host, "admission_directory", return_value=self.base))

    def refused(self, status, *words):
        out, err = StringIO(), StringIO()
        with contextlib.chdir(self.repo), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                contextlib.ExitStack() as stack:
            spies = [stack.enter_context(patch.object(module, name)) for module, name in (
                (cli, "load_plugins"), (plugins, "load"), (plugins, "recover"), (mq, "checked_before_running"),
                (mq, "preflight_before_queued"), (mq.gate_reuse, "candidates"), (mq.Queue, "start"))]
            result = cli.main(["--project", str(self.repo), *words, "--json"])
            self.assertEqual(result, status, err.getvalue())
            for spy in spies: spy.assert_not_called()
        record = json.loads(out.getvalue())
        self.assertEqual(record["exitStatus"], status)
        self.assertIsNone(record["id"])
        self.assertEqual(mq.Queue(self.repo).waiting(), [])
        self.assertFalse(self.counter.exists())
        return record["failure"]["message"]

    def test_selected_lane_stops_the_whole_gate_before_preflight(self):
        data = self.preflight_check()
        data["lanes"]["install"] = {"command": ["install"], "isolation": USER}
        data["queue"]["lanes"] = ["gate", "install"]
        self.publish(data)
        self.commit("code", "feature")
        self.assertIn("clean-user:cli-v1", self.refused(78, "land", "feature"))
        self.assertIn("install", self.refused(78, "queue", "add", "feature"))
        self.refused(78, "land", "--no-gate", "--why", "fixture", "feature")

    def test_main_still_selects_and_protects_a_lane_the_branch_weakens(self):
        data = self.config()
        data["lanes"]["gate"]["isolation"] = VM
        self.publish(data)
        data["lanes"]["other"] = {"command": ["true"]}
        data["queue"]["lanes"] = ["other"]
        del data["lanes"]["gate"]["isolation"]
        self.commit("queuekeeper.json", "weaken", json.dumps(data))
        self.assertIn("clean-vm:cli-v1", self.refused(78, "land", "weaken"))
        data["lanes"]["gate"]["isolation"] = USER
        self.commit("queuekeeper.json", "conflict", json.dumps(data))
        self.assertIn("conflicting", self.refused(2, "land", "conflict"))
        del data["lanes"]["gate"]
        self.commit("queuekeeper.json", "drop", json.dumps(data))
        self.refused(2, "land", "drop")

    def test_named_commit_can_strengthen_the_gate_or_conflict_with_mains_preflight(self):
        data = self.preflight_check()
        for name, status in (("gate", 78), ("check", 2)):
            data["queue"]["preflight"] = []
            data["lanes"][name]["isolation"] = VM
            self.commit("queuekeeper.json", name, json.dumps(data))
            run(self.repo, "git", "checkout", "-q", "main")
            self.refused(status, "land", name)
            del data["lanes"][name]["isolation"]

    def test_operator_matches_main_checkout_even_after_a_project_rename(self):
        data = self.config()
        data["name"] = "new-name"
        self.commit("queuekeeper.json", "renamed", json.dumps(data))
        (self.base / isolation.FILE).write_text(json.dumps({str(self.repo): {"gate": USER}}))
        self.refused(78, "queue", "add", "renamed")

    def test_a_lane_selected_only_by_other_paths_does_not_block_a_submission(self):
        data = self.config()
        data["lanes"]["gate"]["inputs"] = ["src/**"]
        data["lanes"]["install"] = {"command": ["install"], "inputs": ["packaging/**"], "isolation": USER}
        data["queue"]["lanes"] = ["gate", "install"]
        self.publish(data)
        self.commit("src/app", "native")
        self.add("native")
        self.assertEqual(len(mq.Queue(self.repo).waiting()), 1)

    def test_an_unselected_lane_leaves_the_native_gate_alone(self):
        data = self.config()
        data["lanes"]["install"] = {"command": ["install"], "isolation": USER}
        self.publish(data)
        self.commit("code", "native")
        self.add("native")
        self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), 1)

    def test_a_due_full_run_checks_even_lanes_earlier_paths_skipped_before_loading_plugins(self):
        data = self.config()
        data["lanes"]["install"] = {"command": ["install"], "inputs": ["packaging/**"], "isolation": VM}
        data["queue"].update(lanes=["gate", "install"], fullRun={"landings": 1})
        self.publish(data)
        owed = [{"id": "partial", "landedAs": run(self.repo, "git", "rev-parse", "origin/main")}]
        with patch.object(mq, "owed_full_run", return_value=owed), patch.object(cli, "load_plugins") as start, \
                patch.object(plugins, "load") as load, patch.object(mq.Worker, "prepare") as prepare:
            self.assertEqual(cli.main(["--project", str(self.repo), "queue", "run"]), 78)
            start.assert_not_called()
            load.assert_not_called()
            prepare.assert_not_called()

    def test_worker_checks_the_old_path_when_a_source_becomes_documentation(self):
        data = self.config()
        data["lanes"]["gate"]["isolation"] = VM
        (self.repo / "source.py").write_text("content")
        run(self.repo, "git", "add", "source.py")
        self.publish(data)
        base = run(self.repo, "git", "rev-parse", "origin/main")
        run(self.repo, "git", "mv", "source.py", "README.md")
        run(self.repo, "git", "commit", "-qm", "Move code")
        worker = mq.Worker(mq.Queue(self.repo))
        worker.prepare()
        with self.assertRaisesRegex(isolation.Unavailable, "clean-vm"):
            worker.settings(base, run(self.repo, "git", "rev-parse", "HEAD"))

    def test_linked_checkout_uses_the_operators_policy_for_the_main_checkout(self):
        linked = self.base / "linked"
        run(self.repo, "git", "worktree", "add", "--detach", str(linked))
        (self.base / isolation.FILE).write_text(json.dumps({str(self.repo): {"gate": VM}}))
        with patch.object(cli, "load_plugins") as load:
            self.assertEqual(cli.main(["--project", str(linked), "run", "gate"]), 78)
            load.assert_not_called()

    def test_an_operator_requirement_added_after_submission_stops_the_worker_before_pins(self):
        self.commit("code", "feature")
        [entry] = self.add("feature")
        (self.base / isolation.FILE).write_text(json.dumps({str(self.repo): {"gate": VM}}))
        with patch.object(mq.Worker, "pin") as pin, patch.object(cli, "load_plugins") as load, \
                patch.object(mq.Worker, "gate") as gate:
            self.assertEqual(cli.main(["--project", str(self.repo), "queue", "run"]), 78)
            pin.assert_not_called()
            load.assert_not_called()
            gate.assert_not_called()
        self.assertEqual(self.state(entry)["state"], mq.QUEUED)
        self.assertIn("clean-vm:cli-v1", mq.Queue(self.repo).held())

    def test_worker_remembers_main_even_when_the_batch_and_launcher_differ(self):
        data = self.config()
        data["lanes"]["gate"]["isolation"] = VM
        self.publish(data)
        worker = mq.Worker(mq.Queue(self.repo))
        worker.prepare()
        base = run(self.repo, "git", "rev-parse", "origin/main")
        del data["lanes"]["gate"]["isolation"]
        tip = self.commit("queuekeeper.json", "weaken", json.dumps(data))
        with self.assertRaisesRegex(isolation.Unavailable, "clean-vm"):
            worker.settings(base, tip)
        worker.reset(tip)
        for runner in (worker, mq.Beside(worker, checkout=worker.checkout)):
            with patch.object(runner, "run_environment") as start, patch.object(runner, "quick") as quick, \
                    self.assertRaisesRegex(isolation.Unavailable, "clean-vm"):
                runner.gate(["docs", "gate"], "fixture", quick=["docs"])
            start.assert_not_called()
            quick.assert_not_called()

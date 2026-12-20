"""Isolation is mandatory before submission checks, and again on a worker's actual batch."""
import contextlib
from io import StringIO
import json
from unittest.mock import patch

import host_isolation  # noqa: F401
from queuekeeper import cli, isolation, isolation_receipts, merge_queue as mq, plugins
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

    def test_worker_accepts_only_the_matching_parent_receipt_and_runs_whole(self):
        data = self.config()
        data['lanes']['gate']['isolation'] = VM
        self.publish(data)
        worker = mq.Worker(mq.Queue(self.repo))
        worker.prepare()
        worker.protected = data
        worker.reset(run(self.repo, 'git', 'rev-parse', 'origin/main'))
        dispatches = []

        def supervisor(command, *, cwd, log_path, **options):
            request, dispatch, scope = command[-3:]
            self.assertEqual(request, 'clean-vm:cli-v1')
            self.assertEqual(json.loads(scope)['hosts'], [])
            self.assertEqual(command[-4], 'gate')
            self.assertIn('queuekeeper.isolated_execution', command[3])
            dispatches.append(dispatch)
            log_path.write_text('synthetic isolated command output')
            if len(dispatches) == 1:
                return 0  # An older or broken executor gave no trusted receipt.
            record = {'version': 1, 'dispatch': dispatch, 'attempt': 'b' * 32, 'parentId': 'synthetic-parent',
                      'provider': 'tart', 'profile': 'cli-v1', 'profileRevision': 1,
                      'requested': request, 'actual': request, 'state': 'released',
                      'cleanup': 'confirmed', 'physicalHost': 'synthetic', 'outcome': 'passed', 'exitStatus': 0,
                      'workload': {'lane': 'gate', 'project': worker.head(), 'toolkit': 'a' * 40}}
            isolation_receipts.write(isolation_receipts.path_of(cwd, dispatch), record)
            return 0

        with patch.object(mq.isolated_execution, 'check_queue'), patch.object(mq, 'GateWatch'), \
                patch.object(mq.processes, 'run', side_effect=supervisor), \
                patch.object(worker, 'quick') as quick, patch.object(mq.gate_reuse, 'reusable') as reuse:
            for expected in (3, 0):
                status, _ = worker.gate(['gate'], f'synthetic-{expected}', where=('--here',), quick=['gate'],
                                        narrowed={'gate': {'names': ['one']}}, reuse=(data, []))
                self.assertEqual(status, expected)
            quick.assert_not_called()
            reuse.assert_not_called()
        from queuekeeper import events
        ended = [event for event in events.read(worker.queue.directory) if event["kind"] == "gate.ended"]
        self.assertEqual([event["isolation"]["outcome"] for event in ended], ["no-verdict", "passed"])
        self.assertEqual([event["isolation"]["dispatch"] for event in ended], dispatches)
        self.assertEqual(len(set(dispatches)), 2)
        self.assertTrue(worker.isolated_pass('gate', isolation.requirement('gate', VM), worker.head()))

    def test_mixed_gate_uses_native_lane_and_separate_receipts_for_each_provider(self):
        data = self.config()
        data["lanes"].update(account={"command": ["install"], "isolation": USER},
                             guest={"command": ["install"], "isolation": VM})
        data["queue"]["lanes"] = ["gate", "account", "guest"]
        self.publish(data)
        worker = mq.Worker(mq.Queue(self.repo))
        worker.prepare()
        worker.protected = data
        worker.reset(run(self.repo, "git", "rev-parse", "origin/main"))
        calls = []

        def native(name, log, removal):
            calls.append((name, "native"))
            log.write_text("native fixture passed")
            return 0

        def supervisor(command, *, cwd, log_path, **options):
            name, request, dispatch, _ = command[-4:]
            calls.append((name, request))
            provider = "users" if name == "account" else "tart"
            record = {"version": 1, "dispatch": dispatch, "attempt": dispatch,
                      "parentId": "synthetic-parent", "physicalHost": "synthetic", "provider": provider,
                      "profile": "cli-v1", "profileRevision": 1, "requested": request, "actual": request,
                      "state": "released", "cleanup": "confirmed", "outcome": "passed", "exitStatus": 0,
                      "workload": {"lane": name, "project": worker.head(), "toolkit": "a" * 40}}
            isolation_receipts.write(isolation_receipts.path_of(cwd, dispatch), record)
            log_path.write_text("isolated fixture passed")
            return 0

        with patch.object(mq.isolated_execution, "check_queue"), patch.object(mq, "GateWatch"), \
                patch.object(worker, "quick", side_effect=native), \
                patch.object(mq.processes, "run", side_effect=supervisor):
            status, _ = worker.gate(["gate", "account", "guest"], "mixed", quick=["gate"])
        self.assertEqual(status, 0)
        self.assertEqual(calls, [("gate", "native"), ("account", "clean-user:cli-v1"), ("guest", "clean-vm:cli-v1")])
        account = worker.gate_executions["account"]["isolation"]
        guest = worker.gate_executions["guest"]["isolation"]
        self.assertNotEqual(account["dispatch"], guest["dispatch"])
        self.assertEqual(account["provider"], "users")
        self.assertEqual(guest["provider"], "tart")
        self.assertTrue(worker.isolated_pass("account", isolation.requirement("account", USER), worker.head()))
        self.assertTrue(worker.isolated_pass("guest", isolation.requirement("guest", VM), worker.head()))

    def test_native_preflight_does_not_provision_an_isolated_gate_on_the_host(self):
        data = self.preflight_check()
        data['lanes']['gate']['isolation'] = VM
        data['lanes']['provision'] = {'command': ['provision']}
        data['queue']['reuseGate'] = {'gate': ['probe']}
        self.publish(data)
        worker = mq.Worker(mq.Queue(self.repo))
        worker.prepare()
        worker.protected = data
        worker.reset(run(self.repo, 'git', 'rev-parse', 'origin/main'))
        with (patch.object(mq.isolated_execution, 'check_queue'), patch.object(mq, 'GateWatch'),
              patch.object(worker, 'quick', return_value=0) as quick,
              patch.object(worker, 'isolated_gate', return_value=0) as execute):
            status, _ = worker.gate(['check', mq.ImplicitProvision('provision'), 'gate'], 'mixed', quick=['check'])
            self.assertEqual(status, 0)
            self.assertEqual([call.args[0] for call in quick.call_args_list], ['check'])
            self.assertEqual(execute.call_args.args[0], 'gate')

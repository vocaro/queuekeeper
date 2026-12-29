"""Isolation is mandatory before submission checks, and again on a worker's actual batch."""
import contextlib
from io import StringIO
import json
import os
from unittest.mock import patch

import host_isolation  # noqa: F401
from queuekeeper import cli, environment_views, isolation, isolation_receipts, merge_queue as mq, plugins
from test_support.queue import Fixture, run

VM = {"kind": "clean-vm", "profile": "cli-v1"}
OTHER = {"kind": "clean-vm", "profile": "books-ui-v1"}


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
        data["lanes"]["install"] = {"command": ["install"], "isolation": OTHER}
        data["queue"]["lanes"] = ["gate", "install"]
        self.publish(data)
        self.commit("code", "feature")
        self.assertIn("clean-vm:books-ui-v1", self.refused(78, "land", "feature"))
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
        data["lanes"]["gate"]["isolation"] = OTHER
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
        (self.base / isolation.FILE).write_text(json.dumps({str(self.repo): {"gate": OTHER}}))
        self.refused(78, "queue", "add", "renamed")

    def test_a_lane_selected_only_by_other_paths_does_not_block_a_submission(self):
        data = self.config()
        data["lanes"]["gate"]["inputs"] = ["src/**"]
        data["lanes"]["install"] = {"command": ["install"], "inputs": ["packaging/**"], "isolation": OTHER}
        data["queue"]["lanes"] = ["gate", "install"]
        self.publish(data)
        self.commit("src/app", "native")
        self.add("native")
        self.assertEqual(len(mq.Queue(self.repo).waiting()), 1)

    def test_an_unselected_lane_leaves_the_native_gate_alone(self):
        data = self.config()
        data["lanes"]["install"] = {"command": ["install"], "isolation": OTHER}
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

    def test_mixed_gate_uses_native_lane_and_separate_receipts_for_each_profile(self):
        data = self.config()
        data["lanes"].update(books={"command": ["install"], "isolation": OTHER},
                             guest={"command": ["install"], "isolation": VM})
        data["queue"]["lanes"] = ["gate", "books", "guest"]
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
            record = {"version": 1, "dispatch": dispatch, "attempt": dispatch,
                      "parentId": "synthetic-parent", "physicalHost": "synthetic", "provider": "tart",
                      "profile": request.split(":")[1], "profileRevision": 1, "requested": request, "actual": request,
                      "state": "released", "cleanup": "confirmed", "outcome": "passed", "exitStatus": 0,
                      "workload": {"lane": name, "project": worker.head(), "toolkit": "a" * 40}}
            isolation_receipts.write(isolation_receipts.path_of(cwd, dispatch), record)
            log_path.write_text("isolated fixture passed")
            return 0

        with patch.object(mq.isolated_execution, "check_queue"), patch.object(mq, "GateWatch"), \
                patch.object(worker, "quick", side_effect=native), \
                patch.object(mq.processes, "run", side_effect=supervisor):
            status, _ = worker.gate(["gate", "books", "guest"], "mixed", quick=["gate"])
        self.assertEqual(status, 0)
        self.assertEqual(calls, [("gate", "native"), ("books", "clean-vm:books-ui-v1"), ("guest", "clean-vm:cli-v1")])
        books = worker.gate_executions["books"]["isolation"]
        guest = worker.gate_executions["guest"]["isolation"]
        self.assertNotEqual(books["dispatch"], guest["dispatch"])
        self.assertEqual((books["profile"], guest["profile"]), ("books-ui-v1", "cli-v1"))
        self.assertTrue(worker.isolated_pass("books", isolation.requirement("books", OTHER), worker.head()))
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


class FailingGuest(Fixture):
    """Whole rounds whose one lane needs a VM, which a stand-in for the supervisor runs: it fails on a commit that
    holds the file bad. Git's clock moves on between gates, as it does over the minutes a real VM takes, so each round
    gives the same commits new ids."""
    MOST = 12  # gates, by when a queue that never settles is stopped

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(mq, "login_warning", return_value=None))
        self.enterContext(patch.object(isolation.offload_host, "admission_directory", return_value=self.base))
        self.enterContext(patch.object(mq.isolated_execution, "check_queue"))
        self.enterContext(patch.dict(os.environ, {"GIT_COMMITTER_DATE": "1790000000 +0000"}))
        data = self.config()
        data["lanes"]["gate"]["isolation"] = VM
        self.publish(data)
        self.heads, self.batches, self.flakes = [], [], 0
        real = mq.processes.run

        def supervisor(command, *, cwd, log_path=None, **options):
            if not any("isolated_execution" in str(word) for word in command):
                return real(command, cwd=cwd, log_path=log_path, **options)
            if len(self.heads) == self.MOST: raise AssertionError(f"still gating after {self.MOST} gates")
            name, request, dispatch, placement = command[-4:]
            head = run(cwd, "git", "rev-parse", "HEAD")
            self.heads.append(head)
            self.batches.append(json.loads(placement)["entries"])
            os.environ["GIT_COMMITTER_DATE"] = f"{1790000000 + 60 * len(self.heads)} +0000"
            status = int("bad" in run(cwd, "git", "ls-files").split() or len(self.heads) <= self.flakes)
            log_path.write_text("synthetic isolated command output")
            isolation_receipts.write(isolation_receipts.path_of(cwd, dispatch), {
                "version": 1, "dispatch": dispatch, "attempt": dispatch, "parentId": "synthetic-parent",
                "provider": "tart", "profile": "cli-v1", "profileRevision": 1, "requested": request, "actual": request,
                "state": "released", "cleanup": "confirmed", "physicalHost": "synthetic",
                "outcome": "failed" if status else "passed", "exitStatus": status,
                "workload": {"lane": name, "project": head, "toolkit": "a" * 40}})
            return status
        self.enterContext(patch.object(mq.processes, "run", side_effect=supervisor))

    def worked(self):
        with contextlib.redirect_stdout(StringIO()) as said: self.assertEqual(self.work(), 0)
        return said.getvalue()

    def test_a_failing_guest_lane_is_gated_once_more_and_then_bisected_to_its_entry(self):
        for name in ("a", "bad", "c"): self.commit(name, name)
        ids = self.add("a", "bad", "c")
        log = self.worked()
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "failed", "landed"], log)
        self.assertEqual(self.batches[:2], [ids, ids])
        self.assertNotEqual(self.heads[0], self.heads[1])
        self.assertNotEqual(self.batches[2], ids, log)
        self.assertLessEqual({"a", "c"}, self.main_files())
        self.assertNotIn("bad", self.main_files())

    def test_a_guest_lane_that_fails_once_lands_its_batch_after_one_more_gate(self):
        self.flakes = 1
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        log = self.worked()
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"], log)
        self.assertEqual(self.batches, [ids, ids])

    def test_entries_that_join_a_failed_batch_and_a_new_worker_do_not_gate_it_whole_for_ever(self):
        for name in ("a", "b", "c"): self.commit(name, name)
        first = self.add("a", "b")
        queue = mq.Queue(self.repo)
        worker = mq.Worker(queue)
        a, b = (queue.read(identifier) for identifier in first)
        self.assertFalse(worker.gated_before([a, b]))
        worker.regated.add(frozenset(first))
        [c] = [queue.read(identifier) for identifier in self.add("c")]
        next_worker = mq.Worker(queue, progress=json.loads(json.dumps(worker.progress())))
        for each in (worker, next_worker):
            self.assertTrue(each.gated_before([a, b]))
            self.assertTrue(each.gated_before([a, b, c]))
            self.assertFalse(each.gated_before([a]))
            self.assertFalse(each.gated_before([b, c]))
        mq.remove(queue, first[0], quiet=True)
        self.assertNotIn("regated", worker.progress())


class Withdrawn(Fixture):
    """An entry that leaves the queue while its VM lane runs, with and without the receipt that the supervisor writes
    before it sends any Mac work."""

    def state_after(self, receipt):
        self.enterContext(patch.object(isolation.offload_host, "admission_directory", return_value=self.base))
        data = self.config()
        data["lanes"]["gate"]["isolation"] = VM
        self.publish(data)
        self.commit("a", "a")
        with patch.object(mq.isolated_execution, "check_queue"), patch.object(mq, "login_warning", return_value=None):
            [identifier] = self.add("a")
            worker = mq.Worker(mq.Queue(self.repo))
            worker.prepare()
            worker.protected, worker.gating = data, [identifier]
            worker.reset(run(self.repo, "git", "rev-parse", "origin/main"))

            def supervisor(command, *, cwd, cancel, **options):
                if receipt: isolation_receipts.write(isolation_receipts.path_of(cwd, command[-2]), {
                    "dispatch": command[-2], "requested": command[-3], "state": "pending", "stage": "delivery"})
                mq.remove(worker.queue, identifier, quiet=True)
                self.assertTrue(cancel.look())
                raise mq.processes.Canceled("the entry left the queue")

            with patch.object(mq, "GateWatch"), patch.object(mq.processes, "run", side_effect=supervisor):
                status, _ = worker.gate(["gate"], "synthetic", where=("--here",))
        self.assertEqual(status, mq.WITHDRAWN)
        [attempt] = environment_views.history(self.state(identifier))
        return attempt

    def test_a_lane_that_still_waited_for_a_mac_started_no_vm(self):
        attempt = self.state_after(receipt=False)
        self.assertEqual((attempt["state"], attempt["outcome"]), ("not-started", "no-verdict"))
        self.assertNotIn("next", attempt)

    def test_a_lane_already_sent_to_a_mac_stays_uncertain(self):
        attempt = self.state_after(receipt=True)
        self.assertEqual(attempt["state"], "unconfirmed")
        self.assertIn("qk doctor", attempt["next"])

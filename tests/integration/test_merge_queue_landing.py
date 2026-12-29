"""The merge queue against real Git repositories: Landing, entry identifiers, receipts and waiting for the entries ahead."""
import argparse
import contextlib
import functools
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper import agent_results, cli, config as configuration, landing_proofs, merge_queue as mq, offload_host
import host_isolation

from test_support.farm import mac
from test_support.queue import Fixture, run
from test_support.queue_parts import REFUSED

shard_by = "class"


class EntryIdentifiers(Fixture):
    def test_branch_subject_and_explicit_issue_names_are_ref_safe(self):
        self.assertEqual(mq.entry_slug("codex/fix-share-sheet", "Fix #42"), "issue-42-fix-share-sheet")
        self.assertEqual(mq.entry_slug("agent/layout", "Fix layout", "Closes #29"), "issue-29-layout")
        self.assertEqual(mq.entry_slug("codex/layout#29", "Adjust layout"), "issue-29-layout-29")
        self.assertEqual(mq.entry_slug("HEAD", "Fix the share sheet"), "fix-the-share-sheet")
        self.assertEqual(mq.entry_slug("main", "Fix café / layout.. @{x}"), "fix-cafe-layout-x")
        self.assertEqual(mq.entry_slug(None, "🚀"), "change")
        self.assertLessEqual(len(mq.entry_slug("a" * 200, "subject")), 56)

    def test_queue_entry_prefers_a_local_closing_reference_over_other_mentions(self):
        branch = "codex/layout#91"
        self.commit("a.txt", branch)
        run(self.repo, "git", "commit", "--amend", "-qm", "Adjust layout (Refs #42)",
            "-m", "See vocaro/queuekeeper#312 for context.\n\nCloses #1083")
        identifier, = self.add(branch)
        self.assertRegex(identifier, r"^qk\d{4}-issue-1083-layout-91$")

    def test_queue_entry_prefers_an_issue_its_trailer_names_over_one_its_body_mentions(self):
        run(self.repo, "git", "remote", "set-url", "--push", "origin", "git@github.com:example/ExampleLib.git")
        self.commit("a.txt", "codex/layout")
        run(self.repo, "git", "commit", "--amend", "-qm", "Adjust layout",
            "-m", "Later work waits in example/ExampleLib#18.\n\nRefs #17\nCo-Authored-By: A <a@example.com>")
        identifier, = self.add("codex/layout")
        self.assertRegex(identifier, r"^qk\d{4}-issue-17-layout$")

    def test_queue_entry_takes_a_trailer_paragraph_that_stands_apart_from_the_last(self):
        run(self.repo, "git", "remote", "set-url", "--push", "origin", "git@github.com:vocaro/queuekeeper.git")
        self.commit("a.txt", "claude/issue-159-fanout")
        run(self.repo, "git", "commit", "--amend", "-qm", "Report a checkout left behind",
            "-m", "Builds on what #357 reported.\n\nRefs #159\n\nCo-Authored-By: A <a@example.com>")
        identifier, = self.add("claude/issue-159-fanout")
        self.assertRegex(identifier, r"^qk\d{4}-issue-159-")

        # A prose paragraph before the trailers is still the body, so its mention is passed over.
        self.commit("b.txt", "claude/issue-160-fanout")
        run(self.repo, "git", "commit", "--amend", "-qm", "Adjust layout",
            "-m", "Later work waits in #18.\n\nRefs #17\n\nCo-Authored-By: A <a@example.com>")
        identifier, = self.add("claude/issue-160-fanout")
        self.assertRegex(identifier, r"^qk\d{4}-issue-17-")

    def test_queue_entry_only_takes_qualified_references_to_its_origin_repository(self):
        run(self.repo, "git", "remote", "set-url", "--push", "origin", "git@github.com:example/ExampleLib.git")
        self.commit("a.txt", "codex/layout")
        run(self.repo, "git", "commit", "--amend", "-qm", "Adjust layout (vocaro/queuekeeper#312)",
            "-m", "Fixes: https://github.com/vocaro/queuekeeper/issues/312\n\n"
                  "RESOLVES: EXAMPLE/examplelib#1083")
        local, = self.add("codex/layout")
        self.assertRegex(local, r"^qk\d{4}-issue-1083-layout$")

        self.commit("b.txt", "codex/measurement")
        run(self.repo, "git", "commit", "--amend", "-qm", "Measure layout (vocaro/queuekeeper#312)",
            "-m", "See vocaro/queuekeeper#311.\n\nCloses vocaro/queuekeeper#313")
        external, = self.add("codex/measurement")
        self.assertRegex(external, r"^qk\d{4}-measurement$")

    def test_queue_entry_passes_over_an_issue_glued_to_another_repositorys_name(self):
        # historical issue 67 is that repository's issue, which GitHub links to none here (#384).
        run(self.repo, "git", "remote", "set-url", "--push", "origin", "git@github.com:vocaro/queuekeeper.git")
        self.commit("a.txt", "claude/dispatch-retention-by-state")
        run(self.repo, "git", "commit", "--amend", "-qm", "Keep dispatches by state",
            "-m", "As (example-project#67) asked. Closes example-project#68.\n\n"
                  "Refs example/example-project#559\nCo-Authored-By: A <a@example.com>")
        identifier, = self.add("claude/dispatch-retention-by-state")
        self.assertRegex(identifier, r"^qk\d{4}-claude-dispatch-retention-by-state$")

        # A #N standing alone after punctuation is still this repository's.
        self.commit("b.txt", "claude/layout")
        run(self.repo, "git", "commit", "--amend", "-qm", "Adjust layout (#12)",
            "-m", "Unlike example-project#67, this one is ours.")
        identifier, = self.add("claude/layout")
        self.assertRegex(identifier, r"^qk\d{4}-issue-12-claude-layout$")

    def test_new_ids_are_descriptive_and_existing_ids_are_never_overwritten(self):
        self.commit("a.txt", "codex/fix-layout")
        queue = mq.Queue(self.repo)
        queue.save({"id": "qk0007-fix-layout", "submitted": 0, "state": "landed"})
        with patch.object(mq.secrets, "randbelow", side_effect=[7, 8]), queue.locked():
            identifier = mq.entry_identifier(queue, "codex/fix-layout", "Fix layout")
        self.assertEqual(identifier, "qk0008-fix-layout")
        first, = self.add("codex/fix-layout")
        self.assertRegex(first, r"^qk\d{4}-fix-layout$")
        self.assertEqual(self.state(first)["branch"], "codex/fix-layout")

    def test_an_entry_records_the_coding_agent_whose_session_queued_it(self):
        sessions = ("CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")
        self.commit("a.txt", "fix-layout")
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "thread-7"}):
            for name in sessions[:2]: os.environ.pop(name, None)
            first, = self.add("fix-layout")
        self.assertEqual((self.state(first)["agent"], self.state(first)["agentSession"]), ("codex", "thread-7"))
        self.commit("b.txt", "by-hand")
        with patch.dict(os.environ, {}):
            for name in sessions: os.environ.pop(name, None)
            second, = self.add("by-hand")
        self.assertNotIn("agent", self.state(second))


class ConcurrentFarmLandings(Fixture):
    def peer(self, *, independent=False):
        checkout = self.base / "peer"
        origin = self.origin
        if independent:
            origin = self.base / "independent.git"
            shutil.copytree(self.origin, origin)
        run(self.repo, "git", "clone", "-q", str(origin), str(checkout))
        return checkout

    def add_branch(self, root, branch):
        run(root, "git", "checkout", "-qb", branch, "origin/main")
        (root / branch).write_text(branch)
        run(root, "git", "add", branch)
        run(root, "git", "commit", "-qm", f"Add {branch}")
        with patch.object(mq.Queue, "start"):
            return mq.add(root, branch)

    def test_same_origin_on_another_mac_warns_and_its_ended_worker_does_not(self):
        peer = self.peer()
        local_state, peer_state = self.base / "local-admission", self.base / "peer-admission"
        def ask(host, request, **options):
            self.assertEqual(host, "peer-mac")
            self.assertTrue(offload_host.active_landing(request["activeLanding"], local_state))
            return {"active": offload_host.active_landing(request["activeLanding"], peer_state)}

        stated = io.StringIO()
        with contextlib.ExitStack() as active, patch.object(mq.remote, "ask", side_effect=ask), \
                patch.object(mq.farm, "read", return_value=[mac("peer-mac", state=mq.farm.PAUSED)]), \
                contextlib.redirect_stderr(stated):
            with patch.object(offload_host, "admission_directory", return_value=peer_state):
                active.enter_context(mq.advertise_landing(mq.landing_identity(peer)))
            with patch.object(offload_host, "admission_directory", return_value=local_state):
                first = self.add_branch(self.repo, "first")
                self.assertIn("active landing on peer-mac", stated.getvalue())
                self.assertEqual(self.state(first)["state"], mq.QUEUED)
                active.close()
                stated.seek(0)
                stated.truncate()
                second = self.add_branch(self.repo, "second")
                self.assertEqual(self.state(second)["state"], mq.QUEUED)
                self.assertNotIn("active landing", stated.getvalue())
        self.assertTrue(offload_host.landing_marker(mq.landing_identity(peer), peer_state).is_file())

    def test_independent_projects_can_land_while_the_other_mac_has_a_worker(self):
        peer = self.peer(independent=True)
        local_state, peer_state = self.base / "local-admission", self.base / "peer-admission"
        peer_entry = self.add_branch(peer, "peer-file")
        drain = mq.Worker.drain
        check = mq.concurrent_landing
        local_entries = []
        remote_macs = [mac("local-mac")]

        def observe(identity):
            with patch.object(mq.farm, "read", return_value=remote_macs):
                check(identity)

        def ask(host, request, **options):
            directory = peer_state if host == "peer-mac" else local_state
            return {"active": offload_host.active_landing(request["activeLanding"], directory)}

        def overlap(worker):
            if worker.queue.root == peer:
                self.assertTrue(offload_host.active_landing(mq.landing_identity(peer), peer_state))
                remote_macs[:] = [mac("peer-mac")]
                try:
                    with patch.object(offload_host, "admission_directory", return_value=local_state):
                        local_entries.append(self.add_branch(self.repo, "local-file"))
                        self.assertEqual(mq.run(self.repo), 0)
                finally:
                    remote_macs[:] = [mac("local-mac")]
            return drain(worker)

        stated = io.StringIO()
        with patch.object(offload_host, "admission_directory", return_value=peer_state), \
                patch.object(mq, "concurrent_landing", side_effect=observe), \
                patch.object(mq.remote, "ask", side_effect=ask), patch.object(mq.Worker, "drain", overlap), \
                patch.object(mq.Worker, "catch_up"), patch.object(mq, "scan_labeled"), \
                contextlib.redirect_stderr(stated), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mq.run(peer), 0)
        local, = local_entries
        self.assertEqual(self.state(local)["state"], mq.LANDED)
        self.assertEqual(mq.Queue(peer).read(peer_entry)["state"], mq.LANDED)
        self.assertNotIn("active landing", stated.getvalue())

    def test_identity_uses_push_origin_and_an_unreachable_mac_is_advisory(self):
        peer = self.peer(independent=True)
        run(self.repo, "git", "remote", "set-url", "--push", "origin", "git@github.com:Example/Project.git")
        run(peer, "git", "remote", "set-url", "--push", "origin", "https://github.com/example/project")
        self.assertEqual(mq.landing_identity(self.repo), mq.landing_identity(peer))
        with patch.object(mq.farm, "read", return_value=[mac("peer-mac", state=mq.farm.PAUSED)]), \
                \
                patch.object(mq.remote, "ask", side_effect=mq.remote.Unreachable("unreachable", "check the connection")), \
                contextlib.redirect_stderr(io.StringIO()) as stated:
            entry = self.add_branch(self.repo, "feature")
        self.assertEqual(self.state(entry)["state"], mq.QUEUED)
        self.assertNotIn("active landing", stated.getvalue())


class GateReceiptReuse(Fixture):
    def setUp(self):
        super().setUp()
        (self.repo / ".git/info/exclude").write_text(".build/\n")
        self.inputs = self.base / "gate-inputs"
        self.inputs.write_text("toolchain 1")
        self.landing_config = self.config()
        self.landing_config["queue"]["reuseGate"] = {"gate": ["/bin/cat", str(self.inputs)]}
        self.publish(self.landing_config)

    def local_pass(self, *arguments):
        return run(self.repo, sys.executable, "scripts/qk", "run", "--here", "gate", *arguments)

    def receipt_path(self, commit):
        return mq.remote.store(self.repo) / commit / "gate.json"

    def land(self, branch):
        identifier, = self.add(branch)
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.work()
        state = self.state(identifier)
        self.assertEqual(state["state"], "landed", said.getvalue())
        return state, said.getvalue()

    def test_a_verified_lane_is_found_by_tip_and_only_the_other_lane_runs(self):
        other = self.base / "other-gates"
        self.landing_config["lanes"]["integration"] = {
            "command": ["python3", "lane.py", str(other), str(self.base / "other-status")]}
        self.landing_config["queue"]["lanes"] = ["gate", "integration"]
        self.publish(self.landing_config)
        commit = self.commit("feature", "feature")
        self.local_pass()
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2025-01-02T00:00:00+0000"}):
            state, said = self.land("feature")
        self.assertNotEqual(state["landedAs"], commit)
        self.assertEqual(state["gateCandidates"]["gate"]["commit"], commit)
        self.assertEqual(state["reusedGates"], state["gateCandidates"])
        self.assertEqual(agent_results.entry_result(mq.Queue(self.repo), state)["reusedGates"], state["reusedGates"])
        self.assertIn("gate: reused the passing local run", said)
        self.assertEqual((self.gates(), other.read_text()), (1, "x"))

    def test_changed_execution_inputs_run_the_gate_normally(self):
        self.commit("feature", "feature")
        self.local_pass()
        self.inputs.write_text("toolchain 2")
        state, _ = self.land("feature")
        self.assertIn("gateCandidates", state)
        self.assertNotIn("reusedGates", state)
        self.assertEqual(self.gates(), 2)

    def test_missing_probe_does_not_stop_normal_gate(self):
        self.commit("feature", "feature")
        self.local_pass()
        self.inputs.unlink()
        state, _ = self.land("feature")
        self.assertNotIn("reusedGates", state)
        self.assertEqual(self.gates(), 2)

    def test_receipt_replaced_after_submission_runs_the_gate_normally(self):
        commit = self.commit("feature", "feature")
        self.local_pass()
        identifier, = self.add("feature")
        path = self.receipt_path(commit)
        saved = json.loads(path.read_text())
        saved["checkout"] = "a different run"
        path.write_text(json.dumps(saved))
        self.work()
        state = self.state(identifier)
        self.assertEqual(state["state"], "landed")
        self.assertNotIn("reusedGates", state)
        self.assertEqual(self.gates(), 2)

    def test_a_different_batch_tree_runs_the_gate_normally(self):
        self.commit("feature", "feature")
        self.local_pass()
        self.commit("another", "another")
        run(self.repo, "git", "push", "origin", "HEAD:main")
        state, _ = self.land("feature")
        self.assertIn("gateCandidates", state)
        self.assertNotIn("reusedGates", state)
        self.assertEqual(self.gates(), 2)

    def test_a_whole_group_can_reuse_its_member_passes(self):
        self.landing_config["lanes"]["member"] = self.landing_config["lanes"]["gate"]
        self.landing_config["lanes"]["gate"] = {"parallel": ["member"]}
        self.publish(self.landing_config)
        self.commit("feature", "feature")
        self.local_pass()
        state, _ = self.land("feature")
        self.assertIn("gate", state["reusedGates"])
        self.assertEqual(self.gates(), 1)

    def test_a_reused_pass_at_a_new_commit_supplies_counts_to_future_runs(self):
        self.landing_config["lanes"]["gate"]["command"] = [
            "python3", "-c", 'print("Ran 3 tests in 0.001s\\n\\nOK")']
        self.publish(self.landing_config)
        commit = self.commit("feature", "feature")
        self.local_pass()
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2025-01-02T00:00:00+0000"}):
            state, _ = self.land("feature")
        landed = state["landedAs"]
        self.assertNotEqual(landed, commit)
        self.assertIn("gate", state["reusedGates"])
        baseline = cli.count_history.baseline(self.repo, mq.remote.store(self.repo), "gate",
                                              offload_host.mac_name(), landed, mq.remote.HERE)
        self.assertEqual((baseline.commit, baseline.executed), (landed, 3))
        self.assertFalse(self.receipt_path(landed).exists())

    def test_the_current_count_floor_can_reject_a_passing_receipt(self):
        command = self.landing_config["lanes"]["gate"]["command"]
        command[:] = ["python3", "-c", 'import os; print("Ran %s tests in 0.001s\\n\\nOK" % os.environ["FIXTURE_COUNT"])']
        self.publish(self.landing_config)
        self.commit("feature", "feature")
        with patch.dict(os.environ, {"FIXTURE_COUNT": "1"}):
            self.local_pass()
        run(self.repo, "git", "checkout", "-q", "main")
        with patch.dict(os.environ, {"FIXTURE_COUNT": "2"}):
            self.local_pass()
            state, _ = self.land("feature")
        self.assertIn("gateCandidates", state)
        self.assertNotIn("reusedGates", state)

    def test_opt_in_must_come_from_main(self):
        self.landing_config["queue"].pop("reuseGate")
        self.publish(self.landing_config)
        self.landing_config["queue"]["reuseGate"] = {"gate": ["/bin/cat", str(self.inputs)]}
        self.commit("queuekeeper.json", "feature", json.dumps(self.landing_config))
        self.local_pass()
        state, _ = self.land("feature")
        self.assertNotIn("gateCandidates", state)
        self.assertEqual(self.gates(), 2)

    def test_a_partial_run_is_not_a_candidate(self):
        self.commit("feature", "feature")
        self.local_pass("--", str(self.base / "partial"), str(self.status))
        state, _ = self.land("feature")
        self.assertNotIn("gateCandidates", state)
        self.assertNotIn("reusedGates", state)
        self.assertEqual(self.gates(), 1)


class Landing(Fixture):
    def test_advisory_queue_read_error_preserves_wait_status(self):
        parser = argparse.ArgumentParser()
        mq.land_arguments(parser)
        for status in (0, 1, mq.resources.BUSY):
            with self.subTest(status=status), patch.object(mq, "add", return_value="entry"), \
                    patch.object(mq, "wait", return_value=status), \
                    patch.object(mq.Queue, "all", side_effect=OSError("cannot read entries")), \
                    contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertEqual(mq.land(self.repo, parser.parse_args(["--wait"])), status)
                self.assertIn("warning: could not read queue entries for landing budget checks: cannot read entries",
                              said.getvalue())

    def test_the_log_says_where_each_lane_ran_as_eng_run_chose(self):
        """The queue's lanes go where qk run sends every lane, by each Mac's capacity, and
        its log says where each ran and why: here, by the receipt's reason; on another Mac, by its dispatch."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIn("gate exited 0 on this Mac (the farm has no other Mac that takes work now)", said.getvalue())
        # A dispatch record of a run on another Mac names it; a receipt an earlier run wrote here does not.
        worker = mq.Worker.__new__(mq.Worker)
        worker.checkout = self.base / "checkout"
        receipt = worker.checkout / ".build/queuekeeper/gate/source.json"
        receipt.parent.mkdir(parents=True)
        receipt.write_text(json.dumps({"ranOn": "this Mac", "hereBecause": "another Mac is loaded (load 719.0, at or "
                                                                            "above its HEAVY_LOAD_LIMIT=7.5)"}))
        worker.ran_on = None
        self.assertEqual(worker.placed("gate", 0),
                         " on this Mac (another Mac is loaded (load 719.0, at or above its HEAVY_LOAD_LIMIT=7.5))")
        self.assertEqual(worker.placed("gate", time.time() + 60), "")
        worker.ran_on = "worker"
        self.assertEqual(worker.placed("gate", 0), " on worker")
        worker.ran_on = None
        receipt.write_text("{")
        self.assertEqual(worker.placed("gate", 0), "")
        receipt.write_text(json.dumps({"ranOn": "second Mac"}))
        self.assertEqual(worker.placed("gate", 0), "")

    def test_a_gate_sees_sigint_at_its_default_from_a_worker_started_as_a_background_job(self):
        """A non-interactive shell starts `qk land &` with SIGINT and SIGQUIT ignored, and its worker passed that to
        every gate lane until the worker put back the defaults (historical issue 47). Without that reset, the
        negative control, the gate's command sees them ignored."""
        record = self.base / "signals"
        (self.repo / "signals.py").write_text(
            "import signal, sys\nwith open(sys.argv[1], 'a') as out:\n"
            "    out.write(' '.join('ignored' if signal.getsignal(n) == signal.SIG_IGN else 'default'\n"
            "                       for n in (signal.SIGINT, signal.SIGQUIT)) + '\\n')\n")
        run(self.repo, "git", "add", "signals.py")
        self.publish({"schemaVersion": 1, "name": "fixture", "integration": "direct-main",
                      "lanes": {"gate": {"command": ["python3", "signals.py", str(record)]}}})
        before = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGQUIT)}
        for number, handler in before.items(): self.addCleanup(signal.signal, number, handler)
        for reset, seen in ((contextlib.nullcontext(), "default default"),
                            (patch.object(mq.processes, "default_background_signals"), "ignored ignored")):
            with self.subTest(seen=seen):
                for number in before: signal.signal(number, signal.SIG_IGN)
                record.unlink(missing_ok=True)
                self.commit(f"change-{seen[0]}", f"change-{seen[0]}")
                [identifier] = self.add(f"change-{seen[0]}")
                with reset, contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(self.work(), 0)
                self.assertEqual(self.state(identifier)["state"], "landed")
                self.assertEqual(record.read_text(), seen + "\n")

    def test_one_gate_lands_a_whole_batch(self):
        self.commit("a", "a"); self.commit("b", "b"); self.commit("c", "c")
        ids = self.add("a", "b", "c")
        self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed"] * 3)
        self.assertEqual(self.gates(), 1)
        self.assertLessEqual({"a", "b", "c"}, self.main_files())
        # Not one merge, and each change its own commit, with its message.
        log = run(self.repo, "git", "log", "--format=%s", "origin/main").splitlines()
        self.assertEqual(log[:3], ["Add c", "Add b", "Add a"])
        self.assertEqual(run(self.repo, "git", "rev-list", "--merges", "origin/main"), "")
        # What was pushed is what was tested: nothing else moved, and the ref is gone.
        self.assertEqual(run(self.repo, "git", "for-each-ref", "refs/queuekeeper/queue"), "")

    def test_the_branch_moving_after_add_changes_nothing(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        self.commit("later", "a", start="a")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertNotIn("later", self.main_files())

    def test_a_bad_commit_comes_back_and_the_rest_land(self):
        self.commit("a", "a"); self.commit("bad", "bad"); self.commit("c", "c"); self.commit("d", "d")
        ids = self.add("a", "bad", "c", "d")
        self.assertEqual(self.work(), 0)
        states = [self.state(i)["state"] for i in ids]
        self.assertEqual(states, ["landed", "failed", "landed", "landed"])
        self.assertNotIn("bad", self.main_files())
        self.assertLessEqual({"a", "c", "d"}, self.main_files())
        failed = self.state(ids[1])
        self.assertIn("bad: ['bad']", Path(failed["log"]).read_text())
        # all four fail, [a bad] fail, [a] passes, [bad] fails, [bad] fails on the main before a landed too, so it
        # comes back alone (vocaro/queuekeeper#263), then [c d] pass: not one gate per commit plus.
        self.assertEqual(self.gates(), 6)
        self.assertNotIn("conflictWith", failed)
        self.assertTrue(run(self.repo, "git", "rev-parse", "--verify", f"refs/queuekeeper/queue/{ids[1]}"))

    def test_two_that_pass_alone_and_fail_together(self):
        """One half at a time, left passes and lands before right gates, which then fails alone on a main that holds
        left; it passes on the main before left landed, so it comes back naming left, landed (vocaro/queuekeeper#263):
        the pair, left, right, and right on the main before left, 4 gates."""
        self.commit("left", "left"); self.commit("right", "right")
        ids = self.add("left", "right")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.work()
        left, right = (self.state(i) for i in ids)
        self.assertEqual([left["state"], right["state"]], ["landed", "failed"])
        self.assertNotIn("right", self.main_files())
        self.assertEqual(right["conflictWith"], [{"id": ids[0], "sha": left["tip"], "state": "landed"}])
        self.assertIn(f"which now holds {ids[0]} at {left['tip']}, landed in the same bisect, though this commit passes "
                      "on ", right["why"])
        self.assertIn("Rebase onto origin/main", right["why"])
        self.assertIn(f"{ids[1]} sent back naming 1 landed entry after 1 probe", said.getvalue())
        self.assertEqual(self.gates(), 4)
        result = agent_results.lookup(mq.Queue(self.repo), ids[1])
        self.assertEqual(result["failure"]["category"], "fails-together")
        self.assertEqual(result["recovery"]["conflictWith"], right["conflictWith"])

    def test_of_several_landed_the_one_that_breaks_a_later_entry_is_named(self):
        """[a left right] fail; one half at a time, a and then left land, and right fails alone. It passes on the main
        before both, so the search of the landed drops a, and right names left alone (vocaro/queuekeeper#263)."""
        for name in ("a", "left", "right"): self.commit(name, name)
        ids = self.add("a", "left", "right")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.work()
        a, left, right = (self.state(i) for i in ids)
        self.assertEqual([a["state"], left["state"], right["state"]], ["landed", "landed", "failed"], said.getvalue())
        self.assertEqual(right.get("conflictWith"), [{"id": ids[1], "sha": left["tip"], "state": "landed"}],
                         said.getvalue())
        # right on the main before both, then [left right] there: a dropped with one probe.
        self.assertIn(f"{ids[2]} sent back naming 1 landed entry after 2 probes", said.getvalue())

    def test_a_conflict_comes_back_without_costing_the_others_a_gate(self):
        self.commit("same", "one", "one"); self.commit("same", "two", "two"); self.commit("c", "c")
        ids = self.add("one", "two", "c", checked=False)
        self.work()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "conflict", "landed"])
        self.assertIn("same", self.state(ids[1])["why"])
        # Its author learns which entry to wait for before rebasing (#130), and that it alone conflicts (#247).
        self.assertIn(f"conflicts with {ids[0]}, ahead of it, not with origin/main, in same: once it lands, rebase",
                      self.state(ids[1])["why"])
        self.assertNotIn(ids[2], self.state(ids[1])["why"])
        self.assertEqual(self.gates(), 1)

    def test_a_conflict_with_main_alone_names_no_entry(self):
        start = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("same", "one", "one")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("same", "two", "two", start)
        identifier, = self.add("two", checked=False)
        self.work()
        why = self.state(identifier)["why"]
        self.assertIn("conflicts with origin/main, in same: rebase onto origin/main", why)
        self.assertNotIn("once those land", why)

    def test_a_conflict_with_main_behind_an_entry_that_does_not_touch_its_file_names_main(self):
        """Negative control of #247: an entry ahead that changes other files is not what it conflicts with."""
        start = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("same", "one", "one")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("c", "c")
        self.commit("same", "two", "two", start)
        ids = self.add("c", "two", checked=False)
        self.work()
        why = self.state(ids[1])["why"]
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "conflict"])
        self.assertIn("conflicts with origin/main, in same: rebase onto origin/main", why)
        self.assertNotIn(ids[0], why)

    def test_a_conflict_with_main_and_an_entry_ahead_names_both(self):
        """When origin/main has changed the file since the commit's parent as well as an entry ahead, both may be
        what it conflicts with, as before #247."""
        start = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("same", "main", "main")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("same", "one", "one")
        self.commit("same", "two", "two", start)
        ids = self.add("one", "two", checked=False)
        self.work()
        why = self.state(ids[1])["why"]
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "conflict"])
        self.assertIn(f"conflicts with what is ahead of it, origin/main and {ids[0]}, in same: once those land", why)

    def test_a_commit_main_already_holds_needs_no_gate(self):
        tip = self.commit("a", "a")
        run(self.repo, "git", "push", "-q", "origin", f"{tip}:main")
        self.commit("b", "b")
        with patch("builtins.print"):
            self.assertIsNone(mq.add(self.repo, "a"))
        self.assertEqual(mq.Queue(self.repo).all(), [])

    REFUSED = "is a merge, which a queue would have to put on main: rebase the branch's own commits onto origin/main"

    def refused(self, branch):
        """What qk land refuses branch with, having queued nothing."""
        with self.assertRaises(ValueError) as caught, patch("builtins.print"):
            mq.add(self.repo, branch)
        self.assertEqual(mq.Queue(self.repo).all(), [])
        return str(caught.exception)

    def test_a_merge_that_brings_in_another_branchs_commits_is_refused_naming_them(self):
        """A merge of another branch's unlanded work stays refused (#217), and the refusal names what that merge
        brings in, not the branch's own commit or what main holds, and says how to carry it (#262)."""
        other = self.commit("a", "a")
        second = self.commit("a2", "a", start="a")
        own = self.commit("b", "b", start="origin/main")
        run(self.repo, "git", "merge", "-q", "--no-edit", "a")
        merge = run(self.repo, "git", "rev-parse", "HEAD")
        said = self.refused("b")
        self.assertEqual(said, f"{merge[:12]} is a merge that brings in 2 commits origin/main lacks: {other[:12]} Add a; "
                               f"{second[:12]} Add a2. A queue would have to put it on main: take it off the branch and "
                               "cherry-pick those commits onto it, or wait until their own branch lands and merge "
                               "origin/main, and add the branch again")
        self.assertNotIn(own[:12], said)

    def test_a_long_list_of_merged_in_commits_is_bounded_and_counted(self):
        tips = [self.commit("a0", "a")]
        for number in range(1, mq.MERGED_IN_LISTED + 2):
            tips.append(self.commit(f"a{number}", "a", start="a"))
        self.commit("b", "b", start="origin/main")
        run(self.repo, "git", "merge", "-q", "--no-edit", "a")
        said = self.refused("b")
        self.assertIn(f"brings in {mq.MERGED_IN_LISTED + 2} commits origin/main lacks", said)
        self.assertIn("; and 2 more not listed here. A queue", said)
        self.assertEqual([tip[:12] in said for tip in tips], [True] * mq.MERGED_IN_LISTED + [False, False])

    def test_two_merges_name_what_each_brings_in_once(self):
        """The second merge's branch holds the first's commit, which the refusal lists once."""
        first = self.commit("a", "a")
        second = self.commit("c", "c", start="a")
        self.commit("b", "b", start="origin/main")
        run(self.repo, "git", "merge", "-q", "--no-edit", "a")
        one = run(self.repo, "git", "rev-parse", "HEAD")
        run(self.repo, "git", "merge", "-q", "--no-edit", "c")
        two = run(self.repo, "git", "rev-parse", "HEAD")
        self.assertIn(f"{two[:12]}, {one[:12]} are merges that bring in 2 commits origin/main lacks: "
                      f"{first[:12]} Add a; {second[:12]} Add c. A queue would have to put them on main",
                      self.refused("b"))

    def test_a_merge_of_a_branch_main_holds_under_another_sha_keeps_the_rebase_advice(self):
        """A negative control: the queue lands a commit under another SHA, so merging the landed branch brings in no
        patch main lacks, and is still refused. Cherry-picking would add nothing, so the refusal does not say to."""
        start = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("elsewhere", "main-work")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("a", "a", start=start)
        self.commit("elsewhere2", "landed")
        run(self.repo, "git", "cherry-pick", "a")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("b", "b", start="origin/main")
        run(self.repo, "git", "merge", "-q", "--no-edit", "a")
        said = self.refused("b")
        self.assertRegex(said, self.REFUSED)
        self.assertNotIn("cherry-pick", said)

    def synced(self, branch, name, content="x"):
        """branch with a commit adding name, refreshed by merging origin/main after main moves, as the app's
        sync does, and then a commit after the merge. Returns the branch's tip and the merge."""
        self.commit(name, branch, content)
        self.commit("elsewhere", "main-work", start="origin/main")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        run(self.repo, "git", "checkout", "-q", branch)
        run(self.repo, "git", "fetch", "-q", "origin")
        run(self.repo, "git", "merge", "-q", "--no-edit", "origin/main")
        merge = run(self.repo, "git", "rev-parse", "HEAD")
        self.commit("after", branch, start=branch)
        return run(self.repo, "git", "rev-parse", "HEAD"), merge

    def test_a_branch_refreshed_by_merging_main_lands_linear(self):
        """The app's sync merges origin/main into a session's branch: qk land replays the branch's own commits
        onto origin/main, lands them with no merge, and leaves the branch alone, whose work the landing check
        then finds on main (#217)."""
        tip, merge = self.synced("b", "b")
        with patch.object(mq.Queue, "start"), patch("builtins.print") as said:
            identifier = mq.add(self.repo, "b")
        lines = [" ".join(map(str, call.args)) for call in said.call_args_list]
        self.assertEqual(len([line for line in lines if f"dropped {merge[:12]}, a merge of origin/main" in line]), 1)
        entry = self.state(identifier)
        self.assertEqual((entry["replays"], entry["branch"], len(entry["commits"])), (tip, "b", 2))
        self.assertEqual(run(self.repo, "git", "rev-parse", "b"), tip)
        self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertLessEqual({"b", "after", "elsewhere"}, self.main_files())
        self.assertEqual(run(self.repo, "git", "rev-list", "--merges", "origin/main"), "")
        self.assertEqual(run(self.repo, "git", "log", "--format=%s", "-3", "origin/main").splitlines(),
                         ["Add after", "Add b", "Add elsewhere"])
        # Closeout and qk disk's proof: the branch, merge and all, is on main as equal patches.
        self.assertEqual(mq.landing_proofs.contained(lambda *words: mq.git(self.repo, *words), "origin/main", tip),
                         mq.landing_proofs.PATCH_EQUIVALENT)

    def test_a_refreshed_branch_whose_replay_conflicts_is_refused(self):
        """A negative control: main changes the branch's file after the sync, so its commits do not replay."""
        self.synced("b", "same", "branch")
        self.commit("same", "main-again", "main", start="origin/main")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        with self.assertRaises(mq.Refused) as caught, patch("builtins.print"):
            mq.add(self.repo, "b")
        self.assertEqual(mq.Queue(self.repo).all(), [])
        said = str(caught.exception)
        self.assertNotIn("is a merge", said)
        self.assertNotIn("cherry-pick", said)
        self.assertRegex(said, r"[0-9a-f]{12} is not queued: its own commit [0-9a-f]{12} Add same conflicts with "
                               r"origin/main in same \(its lines in conflict: same:1\)")
        self.assertIn("`git rebase origin/main b`", said)
        self.assertEqual(caught.exception.recovery["suggestedCommands"], [["git", "rebase", "origin/main", "b"]])
        self.assertEqual(caught.exception.recovery["action"], "rebase")
        self.assertEqual(run(self.repo, "git", "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_a_sync_that_settled_a_conflict_is_refused(self):
        """A negative control: a merge of main whose tree no clean merge makes carries a change of its own, which
        neither the replay nor the landing check could see."""
        start = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("same", "main-work", "main")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("same", "b", "branch", start=start)
        subprocess.run(["git", "merge", "-q", "--no-edit", "origin/main"], cwd=self.repo, capture_output=True)
        (self.repo / "same").write_text("both")
        run(self.repo, "git", "commit", "-qam", "Merge origin/main")
        tip = run(self.repo, "git", "rev-parse", "HEAD")
        with self.assertRaises(mq.Refused) as caught, patch("builtins.print"):
            mq.add(self.repo, "b")
        said = str(caught.exception)
        self.assertEqual(caught.exception.recovery["suggestedCommands"], [["git", "rebase", "origin/main", "b"]])
        self.assertRegex(said, self.REFUSED)
        self.assertNotIn("cherry-pick", said)
        self.assertIsNone(mq.landing_proofs.contained(lambda *words: mq.git(self.repo, *words), "origin/main", tip))

    def kept_after_landing(self, branch):
        """branch with two commits to one file, A then B rewriting A's lines, landed through the queue onto a main
        that moved meanwhile, so that they land under new IDs, and kept as a worktree keeps it. Returns (A, B)."""
        # Made before they land, not in the same second: commits landed with their old dates and messages would read as
        # copies from before a rewrite of main (mq.old_copies).
        earlier = "2026-01-01T00:00:00Z"
        with patch.dict(os.environ, {"GIT_AUTHOR_DATE": earlier, "GIT_COMMITTER_DATE": earlier}):
            first = self.commit("notes", branch, "a")
            second = self.commit("notes", branch, "b", start=branch)
        self.commit("elsewhere", "main-work", start="origin/main")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        run(self.repo, "git", "checkout", "-q", branch)
        with patch.object(mq.Queue, "start"), patch("builtins.print"):
            identifier = mq.add(self.repo, branch)
        self.assertEqual(self.work(), 0)
        self.assertEqual(run(self.repo, "git", "rev-parse", branch), second)
        self.assertEqual(self.state(identifier)["state"], "landed")
        run(self.repo, "git", "fetch", "-q", "origin")
        self.assertNotEqual(run(self.repo, "git", "merge-base", "origin/main", branch), second)
        return first, second

    def test_a_kept_branch_landed_again_queues_only_its_new_commit(self):
        """A branch kept after its landing holds its landed commits under their old IDs. Landed again with a new
        commit, those are left out as equal patches, as a rebase leaves them out, though A replayed would conflict
        with B's landed copy; the new commit alone lands (#352)."""
        first, second = self.kept_after_landing("kept")
        third = self.commit("more", "kept", start="kept")
        with patch.object(mq.Queue, "start"), patch("builtins.print") as said:
            identifier = mq.add(self.repo, "kept")
        lines = " ".join(" ".join(map(str, call.args)) for call in said.call_args_list)
        self.assertIn(f"dropped {first[:12]}, {second[:12]}, commits origin/main already holds as an equal patch", lines)
        entry = self.state(identifier)
        self.assertEqual((entry["replays"], entry["branch"], len(entry["commits"])), (third, "kept", 1))
        self.assertEqual(run(self.repo, "git", "rev-parse", "kept"), third)
        self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(run(self.repo, "git", "log", "--format=%s", "-4", "origin/main").splitlines(),
                         ["Add more", "Add notes", "Add notes", "Add elsewhere"])
        self.assertEqual(run(self.repo, "git", "show", "origin/main:notes"), "b")

    def test_a_kept_branch_with_nothing_new_has_nothing_to_queue(self):
        self.kept_after_landing("kept")
        with patch.object(mq.Queue, "start"), patch("builtins.print") as said:
            self.assertIsNone(mq.add(self.repo, "kept"))
        self.assertEqual([entry["state"] for entry in mq.Queue(self.repo).all()], ["landed"])
        self.assertIn("as equal patches: nothing to queue", " ".join(map(str, said.call_args.args)))

    def test_a_kept_branch_whose_new_commit_conflicts_is_told_the_rebase_that_leaves_out_what_landed(self):
        """A negative control: the new commit conflicts with origin/main itself, so nothing is queued, and the
        refusal names the landed commits and the rebase that moves the new one alone."""
        first, second = self.kept_after_landing("kept")
        self.commit("more", "main-again", "main", start="origin/main")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("more", "kept", "branch", start="kept")
        with self.assertRaises(mq.Refused) as caught, patch("builtins.print"):
            mq.add(self.repo, "kept")
        self.assertEqual([entry["state"] for entry in mq.Queue(self.repo).all()], ["landed"])
        command = ["git", "rebase", "--onto", "origin/main", second, "kept"]
        words = str(caught.exception)
        self.assertIn(f"{first[:12]}, {second[:12]} are commits origin/main already holds as an equal patch", words)
        self.assertIn(f"`{shlex.join(command)}`", words)
        advice = caught.exception.recovery
        self.assertEqual((advice["reasonCode"], advice["action"], advice["retryable"], advice["suggestedCommands"]),
                         ("already-landed", "rebase", True, [command]))

    def test_a_commit_landed_by_settling_a_conflict_is_still_refused(self):
        """A negative control: a commit main holds only with its conflict settled has another patch, so it is not
        left out, and replayed it conflicts with origin/main as before."""
        start = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("same", "main-work", "main")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        mine = self.commit("same", "b", "branch", start=start)
        self.commit("same", "settled", "both", start="origin/main")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.assertEqual(mq.already_landed(self.repo, mine), [])
        self.commit("more", "b", start="b")
        with self.assertRaises(mq.Refused) as caught, patch("builtins.print"):
            mq.add(self.repo, "b")
        self.assertIn(f"{mine[:12]} conflicts with origin/main, in same", str(caught.exception))

    def test_adding_a_branch_again_replaces_it(self):
        self.commit("a", "a")
        [first] = self.add("a")
        self.commit("a2", "a", start="a")
        with patch.object(mq.Queue, "start"), patch("builtins.print"):
            mq.add(self.repo, "a")
        self.assertEqual(self.state(first)["state"], "removed")
        self.work()
        self.assertLessEqual({"a", "a2"}, self.main_files())
        self.assertEqual(self.gates(), 1)


# A gate lane that runs LANE's gate, then, when the tree it tests has a file named rewrite, rewrites the tracked
# AGENTS.md, as a formatter would, and leaves an untracked build product either way, which is no change.
REWRITING = """import pathlib, subprocess, sys
subprocess.run([sys.executable, "lane.py", *sys.argv[1:]], check=True)
pathlib.Path("product.o").write_text("built")
if pathlib.Path("rewrite").exists(): pathlib.Path("AGENTS.md").write_text("# Formatted\\n")
"""


class LaneChangesItsTree(Fixture):
    """A lane that passes but changes the tracked tree it tested sends the batch back, as the queue pushes the
    commit it built, not the tree the lane leaves; files Git does not track are no change."""
    def setUp(self):
        super().setUp()
        (self.repo / "rewriting.py").write_text(REWRITING)
        (self.repo / ".gitignore").write_text("product.o\n")
        run(self.repo, "git", "add", "rewriting.py", ".gitignore")
        config = self.config()
        config["lanes"]["gate"]["command"] = ["python3", "rewriting.py", str(self.counter), str(self.status)]
        self.publish(config, "Gate through rewriting.py")

    def test_a_lane_that_rewrites_a_tracked_file_sends_its_entry_back_and_the_rest_land(self):
        self.commit("a", "a"); self.commit("rewrite", "rewrite"); self.commit("c", "c")
        ids = self.add("a", "rewrite", "c")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.work()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "failed", "landed"])
        why = self.state(ids[1])["why"]
        self.assertIn("gate passed but changed the tracked files it tested: AGENTS.md.", why)
        self.assertNotIn("product.o", why)
        self.assertNotIn("rerunning", said.getvalue())
        self.assertIn("gate changed the tree it tested, which the same tree does again: no rerun", said.getvalue())
        # origin/main, without the batch, leaves its tree as it was, so the batch's commits are why (#264).
        self.assertIn("on origin/main at", said.getvalue())
        self.assertIn("without changing its tree: the batch's commits change it", said.getvalue())
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertNotIn("rewrite", self.main_files())
        run(self.repo, "git", "fetch", "-q", "origin")
        self.assertEqual(run(self.repo, "git", "show", "origin/main:AGENTS.md"), "# Fixture")

    def test_a_lane_that_changes_main_itself_holds_and_sends_no_entry_back(self):
        """vocaro/queuekeeper#264: when the lane changes origin/main's tree too, without the batch, the change is
        main's, so the queue holds for a session with every entry waiting, and a change that fixes main lands them."""
        (self.repo / "rewrite").write_text("x")
        run(self.repo, "git", "add", "rewrite")
        self.publish(json.loads((self.repo / "queuekeeper.json").read_text()), "Rewrite AGENTS.md in the gate")
        base = run(self.repo, "git", "rev-parse", "HEAD")
        self.commit("a", "a"); self.commit("c", "c")
        ids = self.add("a", "c")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.work()
        self.assertEqual([self.state(i)["state"] for i in ids], ["queued", "queued"])
        self.assertFalse(any(self.state(i).get("why") for i in ids))
        self.assertIn("gate changes origin/main's tree too, without the batch: no entry is sent back", said.getvalue())
        held = mq.Queue(self.repo).held()
        self.assertIn(f"for a session, not the owner: gate changes the tracked files it tests on origin/main at "
                      f"{base[:12]} itself, without any entry: AGENTS.md. ", held)
        self.assertIn("so none is sent back", held)
        self.assertIn("-origin-main-gate.log", held)
        self.assertNotIn("bisect", said.getvalue())
        # A change that leaves main as the lane leaves it, queued and resumed, lands with the rest.
        self.commit("AGENTS.md", "fix", content="# Formatted\n")
        ids += self.add("fix")
        mq.Queue(self.repo).hold_file.unlink()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "landed", "landed"])

    def test_untracked_products_are_no_change(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")

    def test_what_altered_finds_here_and_on_another_mac(self):
        """altered names staged and unstaged edits and deletions, and a moved HEAD, as offload_host.altered does in
        another Mac's checkout, whose finding a dispatch's receipt carries back (altered_remotely)."""
        head = run(self.repo, "git", "rev-parse", "HEAD")
        for find in (mq.altered, lambda checkout, commit: offload_host.altered(checkout, commit)):
            with self.subTest(find=find):
                self.assertEqual(find(self.repo, head), [])
                (self.repo / "product.o").write_text("built")
                (self.repo / "untracked").write_text("new")
                self.assertEqual(find(self.repo, head), [])
                (self.repo / "AGENTS.md").write_text("changed\n")
                (self.repo / "lane.py").unlink()
                (self.repo / "rewriting.py").write_text("staged\n")
                run(self.repo, "git", "add", "rewriting.py")
                self.assertEqual(find(self.repo, head), ["AGENTS.md", "lane.py", "rewriting.py"])
                run(self.repo, "git", "commit", "-qam", "moved")
                self.assertEqual(find(self.repo, head), ["HEAD", "AGENTS.md", "lane.py", "rewriting.py"])
                run(self.repo, "git", "reset", "-q", "--hard", head)
                (self.repo / "untracked").unlink()
        dispatch = self.base / "dispatch"
        dispatch.mkdir()
        self.assertIn("could not be read", mq.altered_remotely(dispatch))
        for receipt, found in (({"result": {"exitStatus": 0}}, []),
                               ({"result": {"altered": ["HEAD", "a.py"]}}, ["HEAD", "a.py"]),
                               ({"result": {"altered": {"error": "git diff failed"}}}, "git diff failed")):
            with self.subTest(receipt=receipt):
                (dispatch / "source.json").write_text(json.dumps(receipt))
                self.assertEqual(mq.altered_remotely(dispatch), found)
        self.assertEqual(mq.altered_words("gate", [f"f{n}" for n in range(12)], " on worker"),
                         "gate passed but changed the tracked files it tested on worker: f0, f1, f2, f3, f4, f5, "
                         "f6, f7, f8, f9 and 2 more. The queue lands the commit it built, not the tree a lane leaves, "
                         "so a lane must leave tracked files as it found them")

    def test_a_lane_on_another_mac_that_changed_its_checkout_fails_the_gate(self):
        """The receipt of the lane's dispatch says what it changed there, which fails the gate as a change here does."""
        worker = mq.Worker.__new__(mq.Worker)
        worker.checkout, worker.ran_on, worker.altered_files = self.repo, "worker", None
        worker.say = lambda line: None
        head = run(self.repo, "git", "rev-parse", "HEAD")
        dispatch, log = self.base / "dispatch", self.base / "gate.log"
        dispatch.mkdir()
        (dispatch / "source.json").write_text(json.dumps({"result": {"altered": []}}))
        self.assertEqual(worker.unaltered("gate", head, log, dispatch), 0)
        self.assertIsNone(worker.altered_files)
        (dispatch / "source.json").write_text(json.dumps({"result": {"altered": ["Sources/App.swift"]}}))
        self.assertEqual(worker.unaltered("gate", head, log, dispatch), mq.ALTERED)
        self.assertIn("changed the tracked files it tested on worker: Sources/App.swift.", worker.altered_files)
        self.assertIn(worker.altered_files, log.read_text())

    def test_queue_remove_says_it_stops_a_gate_in_progress(self):
        parser = argparse.ArgumentParser()
        mq.add_arguments(parser)
        operations = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
        said = next(choice.help for choice in operations._choices_actions if choice.dest == "remove")
        self.assertIn("stops within seconds", said)
        self.assertNotIn("finishes", said)


class CheckedWhenQueued(Fixture):
    """qk land's trial integration finds a conflict with the entries ahead when the entry is queued, not when its
    round starts."""
    def land(self, branch, **options):
        """(the new entry's ID or None, what qk land said, the error it refused with or None), no worker started."""
        said, error = io.StringIO(), None
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            try: mq.add(self.repo, branch, **options)
            except ValueError as refused: error = str(refused)
        identifier = next((e["id"] for e in reversed(mq.Queue(self.repo).all())
                           if e["branch"] == branch and e["state"] in mq.WAITING), None)
        return identifier, said.getvalue(), error

    def worktrees(self):
        return run(self.repo, "git", "worktree", "list", "--porcelain").count("worktree ")

    def test_a_conflict_with_an_entry_ahead_is_refused_and_nothing_is_queued(self):
        self.commit("same", "one", "one"); self.commit("c", "c"); self.commit("same", "two", "two")
        ahead = self.add("one", "c")
        before = self.worktrees()
        identifier, _, error = self.land("two")
        self.assertIsNone(identifier)
        self.assertEqual([e["id"] for e in mq.Queue(self.repo).all()], ahead)
        # for-each-ref sorts by name, and two entries made in one second sort by their random suffix, not their order.
        self.assertEqual(sorted(run(self.repo, "git", "for-each-ref", "--format=%(refname)", "refs/queuekeeper/queue").split()),
                         sorted(f"refs/queuekeeper/queue/{i}" for i in ahead))
        # The files and the entries: all it was checked against, in order, and the one that changes the file.
        self.assertIn("is not queued", error)
        # Only the entry that changes the file, since origin/main holds it as the commit's parent did (#247).
        self.assertIn(f"conflicts with {ahead[0]}, ahead of it, not with origin/main, in same: once it lands", error)
        self.assertIn(f"and, in order, {ahead[0]}, {ahead[1]}; {ahead[0]} changes the files in conflict", error)
        self.assertNotIn(f"{ahead[1]} change", error)
        # The scratch worktree is gone, and Git knows of no other.
        self.assertEqual(self.worktrees(), before)
        self.assertEqual(run(self.repo, "git", "worktree", "list", "--porcelain").count("locked"), 0)
        # The session's checkout is untouched: still on the branch it was, at its tip.
        self.assertEqual(run(self.repo, "git", "symbolic-ref", "--short", "HEAD"), "two")
        self.assertEqual(run(self.repo, "git", "status", "--porcelain"), "")

    def test_an_entry_that_applies_is_queued_as_now(self):
        self.commit("a", "a"); self.commit("b", "b"); self.commit("c", "c")
        ahead = self.add("a", "b")
        before = self.worktrees()
        identifier, said, error = self.land("c")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertIn(f"it applies onto origin/main at", said)
        self.assertIn(f"after {ahead[0]}, {ahead[1]}, as a round would integrate it now", said)
        self.assertEqual(self.worktrees(), before)
        self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(i)["state"] for i in [*ahead, identifier]], ["landed"] * 3)
        self.assertEqual(self.gates(), 1)

    def test_an_entry_that_conflicts_with_main_alone_is_refused_naming_no_entry(self):
        start = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("same", "one", "one")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("same", "two", "two", start)
        identifier, _, error = self.land("two")
        self.assertIsNone(identifier)
        self.assertIn("conflicts with origin/main, in same: rebase onto origin/main", error)
        self.assertIn("Checked against origin/main at", error)
        self.assertNotIn("in order", error)

    def test_a_changelog_conflict_the_worker_settles_is_not_refused(self):
        start = "# Release notes\n\n## Unreleased\n\n- old\n"
        self.commit("CHANGELOG.md", "start", start)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        for name in ("a", "b"): self.commit("CHANGELOG.md", name, start.replace("- old", f"- {name}\n- old"))
        [first] = self.add("a")
        identifier, said, error = self.land("b")
        self.assertIsNone(error)
        self.assertIn("a round would settle", said)
        self.assertIn("kept both sides of CHANGELOG.md, the new lines first", said)
        self.work()
        self.assertEqual([self.state(i)["state"] for i in (first, identifier)], ["landed"] * 2)
        run(self.repo, "git", "fetch", "-q", "origin")
        self.assertIn("- b\n- a\n- old", run(self.repo, "git", "show", "origin/main:CHANGELOG.md"))

    def test_a_changelog_conflict_the_worker_does_not_settle_is_refused(self):
        start = "# Release notes\n\n## Unreleased\n\n- old\n"
        self.commit("CHANGELOG.md", "start", start)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        for name in ("a", "b"): self.commit("CHANGELOG.md", name, start.replace("- old", f"- {name}"))
        [first] = self.add("a")
        identifier, _, error = self.land("b")
        self.assertIsNone(identifier)
        self.assertIn(f"in CHANGELOG.md:", error)
        self.assertIn(f"{first} changes the files in conflict", error)

    def test_a_front_entry_is_checked_against_main_alone(self):
        """--front tests it alone onto main, so the entries behind it are no part of its check; the one behind it
        that its landing makes conflict comes back from its round, as before."""
        self.commit("same", "one", "one"); self.commit("same", "fix", "fix")
        [behind] = self.add("one")
        identifier, said, error = self.land("fix", front=True, why="a fix every entry needs")
        self.assertIsNone(error)
        self.assertIn(", alone, as --front tests it", said)
        self.assertNotIn(behind, said)
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.state(behind)["state"], "conflict")
        # A front entry that conflicts with main itself is refused.
        start = run(self.repo, "git", "rev-parse", "origin/main~1")
        self.commit("same", "late", "late", start)
        late, _, error = self.land("late", front=True)
        self.assertIsNone(late)
        self.assertIn("conflicts with origin/main, in same", error)

    def test_the_round_still_sends_back_what_the_check_could_not_see(self):
        start = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("same", "two", "two"); self.commit("c", "c")
        ids = self.add("two", "c")
        # main moves after the check, by a hand push.
        self.commit("same", "pushed", "pushed", start)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.work()
        self.assertEqual([self.state(i)["state"] for i in ids], ["conflict", "landed"])
        self.assertIn("conflicts with origin/main, in same", self.state(ids[0])["why"])

    def test_an_entry_ahead_that_a_round_would_leave_out_is_named_and_not_held_against_it(self):
        start = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("same", "ahead", "ahead")
        [ahead] = self.add("ahead")
        # main moves under the entry ahead, which its round will send back.
        self.commit("same", "pushed", "pushed", start)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("same", "behind", "behind")
        identifier, said, error = self.land("behind")
        self.assertIsNone(error)
        self.assertIn(f"left out of the check, as a round would leave it: {ahead}, ", said)
        self.assertIn("conflicts with origin/main, in same", said)
        # And named in a refusal too.
        self.commit("same", "third", "third")
        third, _, error = self.land("third")
        self.assertIsNone(third)
        self.assertIn(f"in order, {identifier}; {identifier} changes the files in conflict; left out, as a round "
                      f"would leave it: {ahead}", error)

    def test_the_entries_ahead_are_taken_in_the_order_rounds_land_them(self):
        entries = [{"id": "q-old", "state": "queued", "submitted": 1}, {"id": "t", "state": "testing", "submitted": 3},
                   {"id": "front", "state": "queued", "submitted": 4, "front": True},
                   {"id": "p", "state": "passed", "submitted": 5}, {"id": "q-new", "state": "queued", "submitted": 2}]
        self.assertEqual([e["id"] for e in mq.round_order(entries)], ["p", "t", "front", "q-old", "q-new"])

    def test_the_order_shown_is_the_order_the_worker_chooses(self):
        """Taking the worker's choice again and again gives round_order, whichever options put entries first."""
        entries = [{"id": "old", "submitted": 1}, {"id": "alone", "submitted": 2, "alone": True},
                   {"id": "screen", "submitted": 3, "screenAhead": ["old"]}, {"id": "front", "submitted": 4, "front": True},
                   {"id": "front-later", "submitted": 5, "front": True},
                   {"id": "ungated", "submitted": 6, "noGate": True},
                   {"id": "ungated-front", "submitted": 7, "front": True, "noGate": True}, {"id": "new", "submitted": 8}]
        left, taken = [{"state": "queued", **entry} for entry in entries], []
        shown = [entry["id"] for entry in mq.round_order(left)]
        worker = mq.Worker(mq.Queue(self.repo))
        while left:
            batch = worker.choose(left)
            taken += [entry["id"] for entry in batch]
            left = [entry for entry in left if entry not in batch]
        self.assertEqual(taken, shown)
        self.assertEqual(shown, ["ungated-front", "front", "front-later", "screen", "old", "alone", "ungated", "new"])

    def test_a_branch_added_again_is_not_checked_against_what_it_replaces(self):
        self.commit("same", "a", "one")
        [first] = self.add("a")
        self.commit("same", "a", "rewritten")
        identifier, said, error = self.land("a")
        self.assertIsNone(error)
        self.assertEqual(self.state(first)["state"], "removed")
        self.assertEqual(self.state(identifier)["state"], "queued")

    def test_a_trial_that_cannot_be_made_queues_the_entry(self):
        self.commit("a", "a")
        with patch.object(mq, "trial", side_effect=ValueError("`git worktree add` exited 128: no space")):
            identifier, said, error = self.land("a")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertIn("could not check it against the entries ahead, so the round finds any conflict: `git worktree "
                      "add` exited 128: no space", said)

    def test_the_scratch_worktree_goes_when_the_trial_fails_midway(self):
        self.commit("a", "a")
        before = self.worktrees()
        with patch.object(mq.Trial, "integrate", side_effect=RuntimeError("stopped")):
            identifier, said, _ = self.land("a")
        self.assertIn("stopped", said)
        self.assertEqual(self.worktrees(), before)
        self.assertEqual(self.state(identifier)["state"], "queued")
        # Nor is its record of its maker left, once the worktree has gone (worktree_ownership, #138).
        common = Path(run(self.repo, "git", "rev-parse", "--path-format=absolute", "--git-common-dir"))
        self.assertEqual(list(mq.worktree_ownership.records(common).glob("*.json")), [])

    def test_a_worker_removes_the_scratch_worktree_a_killed_qk_land_left(self):
        common = Path(run(self.repo, "git", "rev-parse", "--path-format=absolute", "--git-common-dir"))
        maker = subprocess.Popen(["true"])
        maker.wait()
        # What a `qk land` killed inside its trial leaves: a locked worktree, and its record naming a maker now gone.
        with patch.object(mq.worktree_ownership, "maker", return_value={"pid": maker.pid, "start": "then"}):
            blocked = mq.worktree_ownership.scratch(self.repo, "refs/remotes/origin/main", "trial", mq.TRIAL_REASON,
                                                    "project")
            path = blocked.__enter__()
        records = list(mq.worktree_ownership.records(common).glob("*.json"))
        self.assertEqual(len(records), 1)
        said = []
        with patch.object(mq.worktree_ownership, "Census",
                          lambda real=mq.worktree_ownership.Census: real(take=lambda: [])):
            [result] = mq.reclaim_scratch(mq.Queue(self.repo), said.append)
        self.assertEqual(result["outcome"], "reclaimed", result)
        self.assertFalse(path.exists())
        self.assertEqual(list(mq.worktree_ownership.records(common).glob("*.json")), [])
        self.assertIn(f"scratch worktree reclaimed {path}", said[0])
        # The block's own end, had it come, finds nothing left to remove.
        blocked.__exit__(None, None, None)

    def test_eng_land_and_eng_queue_add_exit_1_for_a_refusal_as_for_an_entry_that_came_back(self):
        import argparse
        self.commit("same", "one", "one"); self.commit("same", "two", "two")
        self.add("one")
        # Without --wait: with it, a refusal for an entry ahead alone waits for that entry (#302, LandWaitsForAhead).
        for adder, words, call in ((mq.land_arguments, ["two"], mq.land),
                                   (mq.add_arguments, ["add", "two"], mq.main)):
            parser = argparse.ArgumentParser()
            adder(parser)
            said = io.StringIO()
            # A queued entry's wait would last as long as no worker runs: here it ends at once, as for a landing.
            with patch.object(mq.Queue, "start"), patch.object(mq, "wait", return_value=0), \
                    contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
                self.assertEqual(call(self.repo, parser.parse_args(words)), 1)
            self.assertIn("queuekeeper: ", said.getvalue())
            self.assertIn("is not queued", said.getvalue())
            self.assertEqual(len(mq.Queue(self.repo).all()), 1)

    def test_a_refusal_names_the_command_that_waits_for_the_entries_and_the_lines_in_conflict(self):
        """#304: the entries that change the files in conflict, in an `qk queue wait` ready to run; #302: the commit's
        own lines that conflict, from the trial. A conflict with origin/main alone, the negative control, names no
        wait, since nothing ahead is worth waiting for."""
        self.commit("same", "one", "a\nb\nc\nd\n"); self.commit("other", "o", "o\n")
        self.commit("same", "two", "a\nB\nC\nd\n")
        ahead = self.add("one", "o")
        identifier, _, error = self.land("two")
        self.assertIsNone(identifier)
        self.assertIn(f"/scripts/qk queue wait {ahead[0]}, which says whether it landed, so rebase, or came back",
                      error)
        self.assertNotIn(f"queue wait {ahead[0]} {ahead[1]}", error)
        self.assertIn("`qk land --wait` waits for it itself and checks again", error)
        # Of the file both add, only the lines that differ: its second and third.
        self.assertIn("its lines in conflict: same:2-3. ", error)
        start = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("main", "pushed", "pushed")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("main", "late", "late", start)
        identifier, _, error = self.land("late")
        self.assertIsNone(identifier)
        self.assertIn("conflicts with origin/main, in main: rebase", error)
        self.assertIn("its lines in conflict: main:1", error)
        self.assertNotIn("queue wait", error)

    def test_conflict_hunks_are_the_commits_own_lines(self):
        checkout = self.base / "hunks"
        checkout.mkdir()
        (checkout / "f").write_text("keep\n<<<<<<< HEAD\nahead\n=======\nmine 1\nmine 2\n>>>>>>> abc (Mine)\nkeep\n"
                                    "<<<<<<< HEAD\nahead\n||||||| parent\nold\n=======\n>>>>>>> abc (Mine)\nlast\n"
                                    "<<<<<<< HEAD\n=======\nmine 3\n>>>>>>> abc (Mine)\n")
        (checkout / "g").write_text("no blocks\n")
        self.assertEqual(mq.conflict_hunks(checkout, ["f", "g", "gone"]), ["f:2-3", "f before line 5", "f:6"])


    def test_eng_land_from_another_repository_refuses_and_from_a_worktree_or_none_lands(self):
        """Each project's launcher lands its own repository: another project's qk land, run here, would
        queue that project's HEAD or report it landed, exit 0."""
        import argparse
        parser = argparse.ArgumentParser()
        mq.land_arguments(parser)
        other = self.base / "other"
        run(self.base, "git", "init", "-q", str(other))
        worktree = self.base / "worktree"
        run(self.repo, "git", "worktree", "add", "-q", "--detach", str(worktree))
        outside = self.base / "outside"
        outside.mkdir()
        self.commit("a", "a")
        said = io.StringIO()
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            self.assertEqual(mq.land(self.repo, parser.parse_args(["a"]), other / "."), 1)
        self.assertIn(f"queuekeeper: this queuekeeper lands {self.repo}, but the current directory is in {other.resolve()}",
                      said.getvalue())
        self.assertEqual(mq.Queue(self.repo).all(), [])
        for directory in (worktree, outside, self.repo):
            with patch.object(mq.Queue, "start"), patch("builtins.print"), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(mq.land(self.repo, parser.parse_args(["a"]), directory), 0, directory)
        self.assertEqual(len(mq.Queue(self.repo).all()), 1)


class BuiltOnAnEntryAhead(Fixture):
    """A branch that holds a queued entry's commits lands only the rest on top of it, and comes back with it
    (vocaro/queuekeeper#644). The first piece edits a line and then the one beside it, so that its first commit, applied
    again, conflicts."""
    START = "one\ntwo\nthree\nfour\nfive\n"

    def setUp(self):
        super().setUp()
        self.commit("lines", "start", self.START)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.branches()

    def branches(self):
        self.commit("lines", "one", self.START.replace("two", "2"))
        self.edit(self.START.replace("two", "2").replace("three", "3"))
        self.commit("more", "two", start="one")

    def edit(self, content, name="lines"):
        (self.repo / name).write_text(content)
        run(self.repo, "git", "add", name)
        run(self.repo, "git", "commit", "-qm", f"Edit {name}")

    def land(self, branch, **options):
        """(the new entry's ID or None, what qk land said, the refusal it raised or None), no worker started."""
        said, error = io.StringIO(), None
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            try: identifier = mq.add(self.repo, branch, **options)
            except mq.Refused as refused: identifier, error = None, refused
        return identifier, said.getvalue(), error

    def queued(self, branch, **options):
        identifier, said, error = self.land(branch, **options)
        self.assertIsNone(error, said)
        return identifier

    def pieces(self):
        return self.queued("one"), self.queued("two")

    def worked(self):
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        return said.getvalue()

    def states(self, *identifiers):
        return [self.state(identifier)["state"] for identifier in identifiers]

    def subjects(self):
        run(self.repo, "git", "fetch", "-q", "origin")
        return run(self.repo, "git", "log", "--reverse", "--format=%s", "origin/main").splitlines()[2:]

    def assert_both_landed_once(self, first, second):
        self.assertEqual(self.states(first, second), ["landed"] * 2)
        self.assertEqual(self.subjects(), ["Add lines", "Edit lines", "Add more"])
        self.assertEqual(run(self.repo, "git", "show", "origin/main:lines") + "\n",
                         self.START.replace("two", "2").replace("three", "3"))

    def test_applying_a_held_commit_again_would_conflict(self):
        """The cause: the branch applies to main, and its first commit does not apply on top of the entry ahead."""
        run(self.repo, "git", "checkout", "-q", "--detach", "one")
        picked = mq.git(self.repo, "cherry-pick", "two~2")
        self.assertNotEqual(picked.returncode, 0)
        run(self.repo, "git", "cherry-pick", "--abort")

    def test_it_is_queued_behind_the_entry_and_each_commit_lands_once(self):
        first = self.queued("one")
        second, said, error = self.land("two")
        self.assertIsNone(error, said)
        self.assertIn(f"after {first}, as a round would integrate it now", said)
        self.assertIn(f"{second} holds commits of {first}", said)
        self.assertEqual(list(self.state(second)["heldFrom"]), [first])
        self.worked()
        self.assert_both_landed_once(first, second)
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.state(second)["landedCommits"], 1)

    def test_it_lands_after_the_entry_has_landed_under_new_hashes(self):
        first = self.queued("one", front=True)
        second = self.queued("two")
        # A commit picked onto its own parent within the second it was made keeps its hash (vocaro/queuekeeper#678).
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2025-01-02T00:00:00+0000"}):
            self.worked()
        self.assert_both_landed_once(first, second)
        self.assertEqual(self.gates(), 2)
        self.assertNotEqual(self.state(first)["landedAs"], self.state(first)["tip"])

    def test_it_lands_after_the_entry_has_landed_under_its_own_hashes(self):
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2025-01-02T00:00:00+0000"}):
            self.branches()
            first = self.queued("one", front=True)
            second = self.queued("two")
            self.worked()
        self.assert_both_landed_once(first, second)
        self.assertEqual(self.gates(), 2)
        self.assertEqual(self.state(first)["landedAs"], self.state(first)["tip"])

    def test_it_holds_only_the_first_commit_of_the_entry(self):
        run(self.repo, "git", "checkout", "-q", "-B", "partly", "one~1")
        self.edit("x", "other")
        first, second = self.queued("one"), self.queued("partly")
        self.worked()
        self.assertEqual(self.states(first, second), ["landed"] * 2)
        self.assertEqual(self.subjects(), ["Add lines", "Edit lines", "Edit other"])

    def onto_main(self, *commits, **files):
        """Land commits by hand under other IDs, and then a commit of each file named, leaving the queue's entries."""
        run(self.repo, "git", "fetch", "-q", "origin")
        run(self.repo, "git", "checkout", "-q", "--detach", "origin/main")
        # A commit picked onto its own parent within the second it was made keeps its hash (vocaro/queuekeeper#678).
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2025-01-02T00:00:00+0000"}):
            if commits: run(self.repo, "git", "cherry-pick", *commits)
        for name, content in files.items(): self.edit(content, name)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def assert_followed(self, branch, identifier, state="queued"):
        """Landing branch again finds identifier, which holds its tip, and queues and replaces nothing."""
        before = [(entry["id"], entry["state"], entry["tip"]) for entry in mq.Queue(self.repo).all()]
        again, said, error = self.land(branch)
        self.assertIsNone(error, said)
        self.assertEqual(again, identifier, said)
        tip = run(self.repo, "git", "rev-parse", branch)
        self.assertIn(f"{identifier} already holds {tip[:12]} ({state})", said)
        self.assertEqual([(entry["id"], entry["state"], entry["tip"]) for entry in mq.Queue(self.repo).all()], before)

    def followed_while_testing(self, *ahead):
        """Queue the branches ahead, each in a round of its own, and two after them, and land two again in its gate."""
        first = [self.queued(branch, front=True) for branch in ahead]
        second, real, looked = self.queued("two"), mq.Worker.gate, []
        def gate(worker, *words, **options):
            if self.state(second)["state"] == mq.TESTING and not looked:
                looked.append(self.states(*first))
                self.assertTrue(mq.already_landed(self.repo, run(self.repo, "git", "rev-parse", "two")))
                self.assert_followed("two", second, "testing")
            return real(worker, *words, **options)
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2025-01-02T00:00:00+0000"}), \
                patch.object(mq.Worker, "gate", gate):
            self.worked()
        self.assertEqual(looked, [["landed"] * len(ahead)])
        self.assertEqual(self.states(*first, second), ["landed"] * (len(ahead) + 1))

    def test_landed_again_in_its_gate_it_is_followed_once_the_entry_has_landed(self):
        """Its other commit replays onto main as a new commit, which replaced the entry (vocaro/queuekeeper#688)."""
        self.followed_while_testing("one")
        self.assertEqual(self.subjects(), ["Add lines", "Edit lines", "Add more"])

    def test_landed_again_in_its_gate_it_is_followed_though_its_replay_conflicts(self):
        """Its other commit conflicts with main in a changelog, which a round settles and a plain replay does not, so
        that it was refused as not queued (vocaro/queuekeeper#688)."""
        start = "# Release notes\n\n## Unreleased\n\n- old\n"
        self.onto_main(**{"CHANGELOG.md": start})
        run(self.repo, "git", "fetch", "-q", "origin")
        self.branches()
        self.edit(start.replace("- old", "- two\n- old"), "CHANGELOG.md")
        self.commit("CHANGELOG.md", "rival", start.replace("- old", "- rival\n- old"))
        self.followed_while_testing("one", "rival")
        run(self.repo, "git", "fetch", "-q", "origin")
        self.assertIn("- two\n- rival\n- old", run(self.repo, "git", "show", "origin/main:CHANGELOG.md"))

    def test_landed_again_while_queued_it_is_followed(self):
        _, second = self.pieces()
        self.onto_main("two~2", "two~1", more="theirs")
        self.assert_followed("two", second)

    def test_a_replayed_branch_landed_again_is_followed_once_main_has_moved(self):
        """The entry's tip is a replay, and another replay onto the newer main is another commit."""
        self.refreshed()
        second = self.queued("two")
        self.assertEqual(self.state(second)["replays"], run(self.repo, "git", "rev-parse", "two"))
        self.onto_main(further="x")
        self.assert_followed("two", second)

    def test_a_branch_with_a_new_commit_still_replaces_its_entry_once_the_entry_ahead_has_landed(self):
        """A negative control: the entry holds an earlier tip."""
        _, second = self.pieces()
        self.onto_main("two~2", "two~1")
        run(self.repo, "git", "checkout", "-q", "two")
        self.edit("x", "further")
        again = self.queued("two")
        self.assertEqual(self.states(second, again), ["removed", "queued"])

    def test_a_branch_no_unfinished_entry_holds_is_still_refused_for_its_landed_commits(self):
        """Negative controls: an entry withdrawn, or one sent back, no longer holds the branch."""
        settled = [self.queued("two")]
        mq.Queue(self.repo).settle(self.state(settled[0]), mq.REMOVED)
        settled.append(self.queued("two"))
        mq.Queue(self.repo).settle(self.state(settled[1]), mq.CONFLICT)
        self.onto_main("two~2", "two~1", more="theirs")
        identifier, _, error = self.land("two")
        self.assertIsNone(identifier)
        self.assertIn("already holds as an equal patch under another ID", str(error))
        self.assertEqual(error.recovery["reasonCode"], "already-landed")
        self.assertEqual(self.states(*settled), ["removed", "conflict"])

    def assert_comes_back(self, second, words):
        self.assertEqual(self.state(second)["state"], "conflict")
        self.assertIn(words, self.state(second)["why"])
        self.assertNotIn("more", self.main_files())
        self.assertNotIn("Edit lines", self.subjects())
        # The author's own word lands them.
        again = self.queued("two")
        self.assertNotIn("heldFrom", self.state(again))
        self.worked()
        self.assertEqual(self.states(again), ["landed"])
        self.assertEqual(self.subjects(), ["Add lines", "Edit lines", "Add more"])

    def test_it_comes_back_when_the_entry_is_withdrawn(self):
        first, second = self.pieces()
        with contextlib.redirect_stdout(io.StringIO()):
            mq.remove(mq.Queue(self.repo), first)
        self.worked()
        self.assertEqual(self.gates(), 0)
        self.assert_comes_back(second, f"of {first}, which was removed from the queue")

    def test_it_comes_back_when_the_entry_is_replaced_by_a_rewritten_piece(self):
        first, second = self.pieces()
        run(self.repo, "git", "checkout", "-q", "one")
        run(self.repo, "git", "commit", "-q", "--amend", "-m", "Edit lines again")
        replacement = self.queued("one")
        self.worked()
        self.assertEqual(self.states(first, replacement), ["removed", "landed"])
        self.assertEqual(self.state(second)["state"], "conflict")
        self.assertIn(f"of {first}, which {replacement} replaced", self.state(second)["why"])
        self.assertNotIn("more", self.main_files())
        self.assertNotIn("Edit lines", self.subjects())

    def test_a_piece_queued_again_with_a_fix_does_not_depend_on_the_later_piece(self):
        first, second = self.pieces()
        run(self.repo, "git", "checkout", "-q", "one")
        self.edit("x", "fix")
        replacement = self.queued("one")
        self.assertNotIn("heldFrom", self.state(replacement))
        self.worked()
        self.assertEqual(self.states(first, second, replacement), ["removed", "conflict", "landed"])
        self.assertIn("fix", self.main_files())
        self.assertNotIn("more", self.main_files())

    def test_it_comes_back_when_the_entry_fails_its_gate_and_is_bisected_out(self):
        run(self.repo, "git", "checkout", "-q", "one")
        self.edit("x", "bad")
        run(self.repo, "git", "rebase", "-q", "--onto", "one", "one~1", "two")
        first, second = self.pieces()
        said = self.worked()
        self.assertEqual(self.states(first, second), ["failed", "conflict"], said)
        self.assertIn(f"of {first}, which failed and was sent back", self.state(second)["why"])
        self.assertEqual(self.subjects(), [])

    def test_it_alone_comes_back_when_its_own_commit_fails(self):
        run(self.repo, "git", "checkout", "-q", "two")
        self.edit("x", "bad")
        first, second = self.pieces()
        said = self.worked()
        self.assertEqual(self.states(first, second), ["landed", "failed"], said)
        self.assertEqual(self.subjects(), ["Add lines", "Edit lines"])

    def test_it_holds_every_commit_of_an_entry_queued_after_it(self):
        """The other order: the earlier piece, queued behind the later one, is not built on it."""
        second, first = self.queued("two"), self.queued("one")
        self.assertNotIn("heldFrom", self.state(first))
        self.worked()
        self.assertEqual(self.states(second, first), ["landed"] * 2)
        self.assertEqual(self.subjects(), ["Add lines", "Edit lines", "Add more"])

    def test_with_front_it_takes_the_commits_with_it(self):
        first = self.queued("one")
        second = self.queued("two", front=True)
        self.worked()
        self.assert_both_landed_once(first, second)

    def refreshed(self):
        """two with a merge of main, which the queue lands as its own commits replayed, under other IDs."""
        run(self.repo, "git", "checkout", "-q", "-B", "moved", "origin/main")
        self.edit("x", "elsewhere")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        run(self.repo, "git", "checkout", "-q", "two")
        run(self.repo, "git", "merge", "-q", "--no-edit", "moved")

    def test_a_replayed_branch_is_still_known_to_hold_the_entrys_commits(self):
        self.refreshed()
        first, second = self.pieces()
        self.assertEqual(list(self.state(second)["heldFrom"]), [first])
        self.assertNotIn(self.state(first)["commits"][0], self.state(second)["commits"])
        self.worked()
        self.assertEqual(self.states(first, second), ["landed"] * 2)
        self.assertEqual(self.subjects(), ["Edit elsewhere", "Add lines", "Edit lines", "Add more"])

    def test_a_replayed_branch_comes_back_with_the_entry(self):
        self.refreshed()
        first, second = self.pieces()
        with contextlib.redirect_stdout(io.StringIO()):
            mq.remove(mq.Queue(self.repo), first)
        self.worked()
        self.assertEqual(self.states(second), ["conflict"])
        self.assertNotIn("more", self.main_files())

    def test_a_commit_that_only_looks_like_the_entrys_is_not_skipped(self):
        run(self.repo, "git", "checkout", "-q", "-B", "alike", "origin/main")
        run(self.repo, "git", "cherry-pick", "one~1", "one")
        run(self.repo, "git", "commit", "-q", "--amend", "-m", "Edit lines, written again")
        amend = "git commit -q --amend --reset-author --date=2001-01-01T00:00:00 --no-edit"
        run(self.repo, "git", "rebase", "-q", "--force-rebase", "--exec", amend, "origin/main")
        first = self.queued("one")
        identifier, _, error = self.land("alike")
        self.assertIsNone(identifier)
        self.assertIn(f"conflicts with {first}, ahead of it, not with origin/main, in lines", str(error))

    def test_a_real_conflict_with_another_entry_ahead_names_it_alone(self):
        run(self.repo, "git", "checkout", "-q", "-B", "rival", "origin/main")
        self.edit("x", "other")
        self.edit("theirs", "more")
        first, rival = self.queued("one"), self.queued("rival")
        identifier, _, error = self.land("two")
        self.assertIsNone(identifier)
        self.assertIn(f"conflicts with {rival}, ahead of it, not with origin/main, in more: once it lands",
                      str(error))

    def test_it_is_refused_when_a_round_would_send_the_entry_back(self):
        first = self.queued("one")
        run(self.repo, "git", "checkout", "-q", "-B", "moved", "origin/main")
        self.edit("elsewise\n", "lines")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        run(self.repo, "git", "checkout", "-q", "-B", "after", "one")
        self.edit("x", "more")
        identifier, _, error = self.land("after")
        self.assertIsNone(identifier)
        self.assertIn(f"of {first}, which a round would send back", str(error))


class LandWaitsForAhead(Fixture):
    """`qk land --wait` refused for entries ahead alone waits for them and checks again against the whole queue
    (historical issue 302), and `qk queue wait` takes several entries (#304). No worker starts by itself: each
    wait runs the round a worker would."""
    def land(self, branch, waits=None):
        """(exit status, what qk land --wait said, the IDs each wait for entries ahead was given). waits, by the call's
        number from 1, is what to do before that wait looks; by default a worker's round."""
        import argparse
        parser = argparse.ArgumentParser()
        mq.land_arguments(parser)
        real_wait, real_wait_for, given = mq.wait, mq.wait_for, []
        def wait_for(root, identifiers, limit=mq.WAIT_LIMIT, **how):
            given.append(list(identifiers))
            (waits or {}).get(len(given), self.work)()
            return real_wait_for(root, identifiers, limit, **how)
        def wait(root, identifier, limit=mq.WAIT_LIMIT):
            self.work()
            return real_wait(root, identifier, limit)
        said = io.StringIO()
        with patch.object(mq.Queue, "start"), patch.object(mq, "wait_for", wait_for), patch.object(mq, "wait", wait), \
                self.polls(lambda: self.fail("a wait polled: nothing would end it")), \
                contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            status = mq.land(self.repo, parser.parse_args([branch, "--wait"]))
        return status, said.getvalue(), given

    @staticmethod
    def polls(step):
        """A wait's poll, a sleep of mq.POLL, runs step instead; every other sleep, as subprocess's own, is real."""
        real = time.sleep
        return patch.object(mq.time, "sleep", lambda seconds: step() if seconds == mq.POLL else real(seconds))

    def test_landing_budget_warning_reads_main_after_a_new_lane_key_lands(self):
        config = self.config()
        config["lanes"]["device-voiceover"] = {
            "command": ["true"], "devices": ["iPad"], "here": "the fixture device", "compileFirst": ["true"]}
        config["release"] = {"lanes": ["device-voiceover"], "maxCommits": 1}
        self.commit("fix", "fix")
        real_wait = mq.wait

        def wait(root, identifier, limit):
            result = real_wait(root, identifier, limit)
            run(self.repo, "git", "checkout", "-q", "--detach", "origin/main")
            self.publish(config, "Add a release lane with a new key")
            with self.assertRaisesRegex(ValueError, "Invalid lane device-voiceover"):
                mq.config_at(root, mq.MAIN)
            return result

        # What the project's tooling warns of after a landing reads the configuration main holds.
        warned = lambda root, read: [f"release lanes on main: {', '.join(read['release']['lanes'])}"]
        with patch.object(mq, "wait", wait), patch.object(mq.budgets.plugins, "LANDING_WARNINGS", [warned]), \
                patch.object(configuration, "LANE_KEYS", configuration.LANE_KEYS - {"compileFirst"}):
            result, said, _ = self.land("fix")
        self.assertEqual(result, 0, said)
        self.assertIn("landed:", said)
        self.assertIn("release lanes on main: device-voiceover", said)

    def test_it_does_not_land_the_commits_of_an_entry_that_left_while_it_waited(self):
        """two is built on one and conflicts with rival. one is withdrawn while qk land --wait waits for rival, and
        the check it then makes again still knows two was built on it (vocaro/queuekeeper#644)."""
        self.commit("a", "one"); self.commit("same", "rival", "rival")
        self.commit("same", "two", "two", start="one")
        first, rival = self.add("one", "rival")
        def leave():
            with contextlib.redirect_stdout(io.StringIO()): mq.remove(mq.Queue(self.repo), first)
            self.work()
        status, said, given = self.land("two", waits={1: leave})
        self.assertEqual(status, 1, said)
        self.assertEqual(given, [[rival]])
        self.assertIn(f"of {first}, which was removed from the queue", said)
        self.assertNotIn("a", self.main_files())

    def test_behind_an_entry_in_its_gate_that_fails_it_is_queued_and_lands_without_a_second_command(self):
        self.commit("same", "one", "one"); self.commit("bad", "one", "bad", start="one")
        self.commit("same", "two", "two")
        [ahead] = self.add("one")
        mq.Queue(self.repo).mark([self.state(ahead)], mq.TESTING)
        status, said, given = self.land("two")
        self.assertEqual(status, 0, said)
        self.assertEqual(given, [[ahead]])
        self.assertIn(f"conflicts with {ahead}, ahead of it, not with origin/main", said)
        self.assertIn("is not queued; it waits for {}, then checks again against the whole queue".format(ahead), said)
        self.assertIn(f"{ahead} came back", said)
        self.assertEqual(self.state(ahead)["state"], "failed")
        mine = next(e for e in mq.Queue(self.repo).all() if e["branch"] == "two")
        self.assertEqual(mine["state"], "landed")
        self.assertIn(f"landed: {mine['landedAs']}", said)

    def test_behind_an_entry_that_lands_and_still_conflicts_it_is_refused_saying_to_rebase(self):
        """The negative control: once the entry ahead lands, the conflict is with origin/main, which no wait ends."""
        self.commit("same", "one", "one"); self.commit("same", "two", "two")
        [ahead] = self.add("one")
        status, said, given = self.land("two")
        self.assertEqual(status, 1, said)
        self.assertEqual(given, [[ahead]])
        self.assertEqual(self.state(ahead)["state"], "landed")
        self.assertIn("all landed: rebase onto origin/main", said)
        self.assertIn("conflicts with origin/main, in same: rebase onto origin/main and add it again", said)
        self.assertFalse(any(e["branch"] == "two" for e in mq.Queue(self.repo).all()))

    def test_a_conflict_with_origin_main_is_refused_at_once_with_no_wait(self):
        start = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("same", "one", "one")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("same", "two", "two", start)
        status, said, given = self.land("two")
        self.assertEqual((status, given), (1, []), said)
        self.assertNotIn("qk land --wait: waits", said)

    def test_each_wake_checks_against_the_whole_queue_and_waits_for_an_entry_queued_meanwhile(self):
        """#302's second case: while it waited, another entry touching the same lines was queued; the check after the
        wake names it, and the wait goes on for it."""
        self.commit("same", "one", "one"); self.commit("same", "two", "two"); self.commit("same", "three", "three")
        [first] = self.add("one")
        meanwhile = []
        def first_wait():
            mq.Queue(self.repo).settle(self.state(first), mq.FAILED, why="its gate failed")
            meanwhile.extend(self.add("three", checked=False))
        status, said, given = self.land("two", waits={1: first_wait})
        self.assertEqual(given, [[first], meanwhile])
        self.assertEqual(self.state(meanwhile[0])["state"], "landed")
        # And once that one landed, its conflict is with origin/main: rebase.
        self.assertEqual(status, 1, said)
        self.assertIn("conflicts with origin/main, in same: rebase", said)

    def lined(self, **branches):
        """Push a file `same` of 16 lines to main, then make each branch from there, replacing its own line of it."""
        lines = "".join(f"{line}\n" for line in "abcdefghijklmnop")
        self.commit("same", "start", lines)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        start = run(self.repo, "git", "rev-parse", "HEAD")
        for branch, line in branches.items():
            self.commit("same", branch, lines.replace(f"{line}\n", f"{branch} {line}\n"), start)

    def land_first(self, first, second):
        """A step in which first lands while second stays queued, as when second's lanes wait for a Mac."""
        def step():
            queue = mq.Queue(self.repo)
            [record] = queue.directory.rglob(f"{second}.json")
            kept = record.read_bytes()
            record.unlink()
            try: self.work()
            finally: record.write_bytes(kept)
            self.assertEqual([self.state(i)["state"] for i in (first, second)], ["landed", "queued"])
        return step

    def come_back(self, identifier):
        return lambda: mq.Queue(self.repo).settle(self.state(identifier), mq.FAILED, why="its gate failed")

    def test_the_first_landing_that_leaves_a_conflict_with_main_ends_the_wait_while_another_is_queued(self):
        """vocaro/queuekeeper#440: two entries change the file and only the first conflicts. Once it lands the conflict
        is with origin/main, so the wait ends for the rebase rather than lasting as long as the second."""
        self.lined(one="b", two="o", mine="b")
        first, second = self.add("one", "two")
        status, said, given = self.land("mine", waits={1: self.land_first(first, second)})
        self.assertEqual(status, 1, said)
        self.assertEqual(given, [[first, second]])
        self.assertIn(f"{second} (queued) still waiting: checks again now", said)
        # Nothing more to wait for, though the second changes the file too.
        self.assertIn("conflicts with origin/main, in same: rebase onto origin/main", said)
        self.assertEqual(said.count("queue wait"), 1, said)
        self.assertEqual(self.state(second)["state"], "queued")
        self.assertFalse(any(e["branch"] == "mine" for e in mq.Queue(self.repo).all()))

    def test_the_first_return_that_clears_the_conflict_queues_the_commit_while_another_is_queued(self):
        """vocaro/queuekeeper#440. A landing leaves the commit the same changes to apply onto, so what clears its
        conflict is an entry that comes back."""
        self.lined(one="b", two="o", mine="b")
        first, second = self.add("one", "two")
        seen, real_add = [], mq.add
        def add(*words, **options):
            identifier = real_add(*words, **options)
            seen.append(self.state(second)["state"])
            return identifier
        with patch.object(mq, "add", add): status, said, given = self.land("mine", waits={1: self.come_back(first)})
        self.assertEqual(status, 0, said)
        self.assertEqual((given, seen), ([[first, second]], ["queued"]))
        self.assertIn(f"{first} came back", said)

    def test_a_landing_elsewhere_in_the_file_keeps_the_wait_for_the_entry_that_conflicts(self):
        """The first landing changes the file too, but the commit applies to origin/main itself, so the wait goes on for
        the second alone, whose return lets the commit land as it is."""
        self.lined(one="o", two="b", mine="b")
        first, second = self.add("one", "two")
        status, said, given = self.land("mine", waits={1: self.land_first(first, second), 2: self.come_back(second)})
        self.assertEqual(status, 0, said)
        self.assertEqual(given, [[first, second], [second]])
        self.assertIn(f"conflicts with {second}, ahead of it, not with origin/main", said)

    def test_the_limit_covers_every_wait_and_a_held_queue_ends_one(self):
        import argparse
        self.lined(one="o", two="b", mine="b")
        first, second = self.add("one", "two")
        parser = argparse.ArgumentParser()
        mq.land_arguments(parser)
        limits, checks, clock, real_wait_for, real_add = [], [], [1000.0], mq.wait_for, mq.add
        def wait_for(root, identifiers, limit, **how):
            limits.append(limit)
            if len(limits) == 1: self.land_first(first, second)()
            return real_wait_for(root, identifiers, limit, **how)
        def add(*words, **options):
            checks.append(clock[0])
            clock[0] += 30  # each check takes 30 s of the limit
            return real_add(*words, **options)
        def poll(): clock[0] += 60
        said = io.StringIO()
        with patch.object(mq.Queue, "start"), patch.object(mq, "wait_for", wait_for), patch.object(mq, "add", add), \
                patch.object(mq.time, "monotonic", lambda: clock[0]), self.polls(poll), \
                contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            status = mq.land(self.repo, parser.parse_args(["mine", "--wait", "--limit", "100"]))
        self.assertEqual(status, mq.resources.BUSY, said.getvalue())
        self.assertEqual(limits, [70, 40])
        # The first check and one for the landing: a poll at which nothing settled makes none.
        self.assertEqual(len(checks), 2)
        self.assertEqual(self.state(second)["state"], "queued")
        status, said, given = self.land("mine", waits={1: lambda: mq.Queue(self.repo).hold("for a test")})
        self.assertEqual((status, given), (mq.resources.BUSY, [[second]]), said)
        self.assertIn(f"{second} (queued) waiting, and the queue is held", said)

    def test_eng_queue_wait_takes_several_entries_and_a_return_to_queued_keeps_it_going(self):
        self.commit("a", "a"); self.commit("bad", "b")
        ids = self.add("a", "b")
        queue = mq.Queue(self.repo)
        # Each poll moves the queue one step: a gate starts, a --front entry sends it back to queued, a round settles.
        steps = [lambda: queue.mark([self.state(ids[0])], mq.TESTING),
                 lambda: queue.mark([self.state(ids[0])], mq.QUEUED), self.work]
        slept = []
        def poll():
            slept.append(mq.POLL)
            steps[len(slept) - 1]()
        import argparse
        parser = argparse.ArgumentParser()
        mq.add_arguments(parser)
        said = io.StringIO()
        with patch.object(mq.Queue, "start"), self.polls(poll), contextlib.redirect_stdout(said):
            status = mq.main(self.repo, parser.parse_args(["wait", *ids]))
        self.assertEqual(len(slept), 3)
        self.assertEqual(status, 1, said.getvalue())
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "failed"])
        self.assertIn(f"{ids[1]} came back, so a commit that conflicted with it may apply as it is", said.getvalue())
        # Each landed: 0, saying to rebase. An unknown ID is refused before any wait.
        self.commit("c", "c"); self.commit("d", "d")
        more = self.add("c", "d")
        with patch.object(mq.Queue, "start"), self.polls(self.work), \
                contextlib.redirect_stdout(io.StringIO()) as landed:
            self.assertEqual(mq.wait_for(self.repo, more), 0)
        self.assertIn("all landed: rebase onto origin/main", landed.getvalue())
        with self.assertRaisesRegex(ValueError, "The queue has no entry nobody"):
            mq.wait_for(self.repo, [more[0], "nobody"])
        # Held, while one still waits: 75.
        self.commit("e", "e")
        [held] = self.add("e")
        mq.Queue(self.repo).hold("for a test")
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(io.StringIO()) as waiting:
            self.assertEqual(mq.wait_for(self.repo, [held, more[0]]), mq.resources.BUSY)
        self.assertIn(f"{held} (queued) waiting, and the queue is held", waiting.getvalue())


class RefusedForEntriesAhead(Fixture):
    """While `qk land --wait` waits for entries ahead, its own branch is in no queue: each line of the wait and its
    last one say so, whichever way it ends, and `--json` gives `queued` (vocaro/queuekeeper#673)."""
    # qk land in a process of its own, for a real signal to end: argv is the project, how many times qk land adds the
    # branch before the signal, whether the signal comes "before" or "after" that add or at a "poll", its name, and
    # qk's words.
    CHILD = """
import os, signal, sys, time
sys.path[:0] = [{src!r}, {tests!r}]
import host_isolation
from queuekeeper import cli, merge_queue as mq
project, turn, when, name, *words = sys.argv[1:]
mq.Queue.start = lambda self: None
mq.preflight_before_queued = lambda *ignored: None
cli.plugins.recover = lambda *ignored: None
adds, real_add, real_sleep = [], mq.add, time.sleep
# A task stop can deliver its signal twice.
def stop(): [os.kill(os.getpid(), getattr(signal, name)) for _ in range(2)]
def add(*arguments, **options):
    adds.append(1)
    due = len(adds) == int(turn)
    if due and when == "before": stop()
    identifier = real_add(*arguments, **options)
    if due and when == "after": stop()
    return identifier
def sleep(seconds):
    if seconds != mq.POLL: return real_sleep(seconds)
    if when == "poll": stop()
    for entry in mq.Queue(project).waiting(): mq.Queue(project).settle(entry, mq.FAILED, why="its gate failed")
mq.add, mq.time.sleep = add, sleep
sys.exit(cli.main(["--project", project, *words]))
"""

    def setUp(self):
        super().setUp()
        self.commit("same", "one", "one")
        self.mine = self.commit("same", "two", "two")
        [self.ahead] = self.add("one")

    def qk(self, *words, step=lambda: None):
        """(exit status, what it said, its JSON result or None). step is what each poll of the wait does."""
        said, out = io.StringIO(), io.StringIO()
        structured = "--json" in words
        with patch.object(mq.Queue, "start"), patch.object(cli.plugins, "recover"), LandWaitsForAhead.polls(step), \
                contextlib.chdir(self.repo), contextlib.redirect_stderr(said), \
                contextlib.redirect_stdout(out if structured else said):
            status = cli.main(["--project", str(self.repo), *words])
        return status, said.getvalue(), json.loads(out.getvalue()) if structured else None

    def stopped(self, turn, when, name, *words):
        """The same of a process that the signal name ends."""
        script = self.CHILD.format(src=str(ROOT / "src/python"), tests=str(ROOT / "tests"))
        done = subprocess.run([sys.executable, "-c", script, str(self.repo), str(turn), when, name, *words],
                              capture_output=True, text=True, cwd=self.repo)
        return done.returncode, done.stdout, done.stderr

    def mine_queued(self):
        return [entry["id"] for entry in mq.Queue(self.repo).waiting() if entry["branch"] == "two"]

    def assert_ends_unqueued(self, said, why, again="python3 scripts/qk land two --wait"):
        last = said.splitlines()[-1]
        self.assertTrue(last.startswith(f"{self.mine[:12]} is still not queued, and nothing lands it until it is: "), said)
        self.assertIn(why, last)
        self.assertTrue(last.endswith(f"run again: {again}"), last)
        self.assertEqual(self.mine_queued(), [])

    def assert_unqueued_result(self, status, result, code):
        self.assertEqual((result["exitStatus"], result["queued"], result["id"], result["commit"]),
                         (status, False, None, self.mine))
        self.assertEqual((result["state"], result["terminal"], result["waitsFor"]), ("waiting", False, [self.ahead]))
        self.assertEqual(result["recovery"]["reasonCode"], code)
        self.assertIn("is still not queued", result["recovery"]["message"])
        self.assertEqual(result["recovery"]["suggestedCommands"][-1],
                         ["qk", "--project", str(self.repo), "land", "two", "--wait", "--json"])

    def test_the_limit_ends_the_wait_saying_the_branch_is_not_queued(self):
        status, said, _ = self.qk("land", "two", "--wait", "--limit", "0")
        self.assertEqual(status, 75)
        self.assert_ends_unqueued(said, f"{self.ahead} (queued) still waiting when this wait reached its limit",
                                  "python3 scripts/qk land two --wait --limit 0")
        status, _, result = self.qk("land", "two", "--wait", "--json", "--limit", "0")
        self.assertEqual(status, 75)
        self.assertEqual(result["recovery"]["suggestedCommands"][-1][-2:], ["--limit", "0"])
        result["recovery"]["suggestedCommands"][-1][-2:] = []
        self.assert_unqueued_result(75, result, "wait-limit")

    def test_a_queue_held_meanwhile_ends_the_wait_saying_the_branch_is_not_queued(self):
        def hold(): mq.Queue(self.repo).hold("for a session: a Mac\nneeds repair")
        status, said, _ = self.qk("land", "two", "--wait", step=hold)
        self.assertEqual(status, 75)
        self.assert_ends_unqueued(said, "the queue is held for a session: a Mac needs repair")
        status, _, result = self.qk("land", "two", "--wait", "--json")
        self.assertEqual(status, 75)
        self.assert_unqueued_result(75, result, "queue-held")
        self.assertEqual(result["recovery"]["responsibleParty"], "session")
        self.assertIn("doctor", result["recovery"]["suggestedCommands"][0])

    def test_every_line_of_the_wait_says_the_branch_is_not_queued(self):
        """An agent reads the last lines while the wait goes on, so the first ones are not enough."""
        queue, clock = mq.Queue(self.repo), [1000.0]
        def round_(name):
            def change(state):
                state.clear()
                state.update(round=name, started=time.time(), entries=[self.ahead], gates={})
            queue.note(change)
        steps = [lambda: round_("R1"), lambda: None,
                 lambda: queue.settle(self.state(self.ahead), mq.FAILED, why="its gate failed")]
        def poll():
            clock[0] += mq.HEARTBEAT
            steps.pop(0)()
        real_add, adds = mq.add, []
        def add(*words, **options):
            adds.append(1)
            if len(adds) > 1: raise ValueError("stop here")
            return real_add(*words, **options)
        round_("R0")
        with patch.object(mq.Queue, "working", return_value=True), patch.object(mq, "add", add), \
                patch.object(mq.time, "monotonic", lambda: clock[0]), \
                patch.object(mq, "Follow", functools.partial(mq.Follow, clock=lambda: clock[0])):
            status, said, _ = self.qk("land", "two", "--wait", step=poll)
        self.assertEqual(status, 2, said)
        mine, lines = self.mine[:12], said.splitlines()
        self.assertTrue(lines[0].startswith(f"queuekeeper: {mine} is not queued: "), said)
        self.assertEqual(lines[1], f"qk land --wait: {mine} is not queued; it waits for {self.ahead}, then checks again "
                                   "against the whole queue")
        self.assertTrue(lines[2].startswith(
            f"{mine} is not queued; it waits for {self.ahead}, which is in round R0, 1 entry, whose gate has not "
            f"started; {self.ahead}'s landing estimate unknown: "), said)
        self.assertTrue(lines[3].startswith(f"{mine} is not queued; it waits for {self.ahead}, which is in round R1"), said)
        self.assertTrue(lines[4].startswith(
            f"heartbeat: {mine} is not queued; it waits for {self.ahead}, which is in round R1"), said)
        self.assertIn(f"{mine} is not queued yet: qk land --wait checks it again now", lines)
        # A failure of the check, too, leaves it unqueued.
        self.assertTrue(lines[-2].startswith(f"{mine} is still not queued"), said)
        self.assertIn("stop here", lines[-2])
        self.assertEqual(lines[-1], "queuekeeper: stop here")

    def test_a_signal_ends_the_wait_saying_the_branch_is_not_queued(self):
        for name in ("SIGINT", "SIGTERM"):
            with self.subTest(name):
                number = getattr(signal, name)
                status, out, err = self.stopped(1, "poll", name, "land", "two", "--wait")
                self.assertEqual(status, -number, err)
                self.assertNotIn("Traceback", err)
                self.assert_ends_unqueued(out, f"{name} ended this command while it waited for {self.ahead}")
        status, out, err = self.stopped(1, "poll", "SIGTERM", "land", "two", "--wait", "--json")
        self.assertEqual(status, -signal.SIGTERM, err)
        self.assert_unqueued_result(128 + signal.SIGTERM, json.loads(out), "wait-interrupted")
        self.assert_ends_unqueued(err, "SIGTERM", "python3 scripts/qk land two --wait --json")

    def test_a_signal_in_the_check_after_the_wait_says_whether_the_branch_was_queued(self):
        status, out, err = self.stopped(2, "before", "SIGTERM", "land", "two", "--wait")
        self.assertEqual(status, -signal.SIGTERM, err)
        self.assert_ends_unqueued(out, "SIGTERM")
        mq.Queue(self.repo).settle(self.state(self.ahead), mq.QUEUED)
        [self.ahead] = self.add("one")
        status, out, err = self.stopped(2, "after", "SIGTERM", "land", "two", "--wait", "--json")
        self.assertEqual(status, -signal.SIGTERM, err)
        [identifier] = self.mine_queued()
        self.assertNotIn("still not queued", err)
        self.assertIn(f"{identifier} is queued, and stays queued without this command", err.splitlines()[-1])
        result = json.loads(out)
        self.assertEqual((result["queued"], result["id"], result["state"], result["exitStatus"]),
                         (True, identifier, mq.QUEUED, 128 + signal.SIGTERM))

    def test_a_refusal_after_the_wait_ends_saying_the_branch_is_not_queued(self):
        """Its first refusal is unchanged, as no wait hid it."""
        status, said, _ = self.qk("land", "two", "--wait", step=self.work)
        self.assertEqual(status, 1, said)
        self.assertIn("conflicts with origin/main, in same: rebase", said)
        self.assert_ends_unqueued(said, "the check after the wait refused it")
        status, said, _ = self.qk("land", "two", "--wait")
        self.assertEqual((status, len(said.splitlines())), (1, 1), said)
        _, _, result = self.qk("land", "two", "--wait", "--json")
        self.assertEqual((result["state"], result["queued"]), ("refused", False))

    def test_run_again_it_waits_again_and_queues_the_branch_by_itself_once_it_applies(self):
        self.assertEqual(self.qk("land", "two", "--wait", "--limit", "0")[0], 75)
        # The entry ahead fails its gate, and a later poll's round lands the branch.
        steps = [lambda: mq.Queue(self.repo).settle(self.state(self.ahead), mq.FAILED, why="its gate failed"), self.work]
        status, said, result = self.qk("land", "two", "--wait", "--json", step=lambda: steps.pop(0)())
        self.assertEqual(status, 0, said)
        self.assertEqual((result["queued"], result["state"]), (True, mq.LANDED))
        self.assertIn(f"queued {result['id']}: 1 commit(s)", said)
        # Once queued, no line says otherwise.
        self.assertNotIn("not queued", said.split(f"queued {result['id']}")[1])

    def test_queue_wait_on_the_entry_ahead_and_a_queued_branchs_own_wait_say_what_they_did(self):
        status, said, result = self.qk("queue", "wait", self.ahead, "--limit", "0")
        self.assertEqual((status, said), (75, f"{self.ahead} is still queued after 0s\n"))
        status, _, result = self.qk("queue", "wait", self.ahead, "--limit", "0", "--json")
        self.assertEqual((status, result["id"]), (75, self.ahead))
        self.assertNotIn("queued", result)
        status, said, _ = self.qk("land", "one", "--wait", "--limit", "0")
        self.assertEqual(status, 75)
        self.assertEqual(said.splitlines()[-1], f"{self.ahead} is still queued after 0s")
        self.assertNotIn("not queued", said)
        status, _, result = self.qk("land", "one", "--wait", "--limit", "0", "--json")
        self.assertEqual((status, result["queued"], result["id"]), (75, True, self.ahead))
        self.assertEqual(result["recovery"]["message"], "The wait ended at its limit; the entry is still in the queue.")


class NegatedClaims(unittest.TestCase):
    """What landing_proofs.negated reads as a closing claim its own clause denies."""
    def test_each_form_of_negation_is_refused(self):
        for message in ("This does not fix #43.", "This doesn't fix #43.", "This doesn’t fix #43.",
                        "This cannot close #43.", "This will never resolve #43.", "This no longer fixes #43.",
                        "Landed without the fix #43.", "NOT fixed #43."):
            with self.subTest(message):
                self.assertEqual(landing_proofs.negated(message), [(1, message, "#43")])

    def test_a_few_words_may_stand_between_and_more_may_not(self):
        for message in ("It does not yet fix #43.", "It does not by itself fix #43.", "It does not on its own fix #43."):
            with self.subTest(message):
                self.assertEqual(len(landing_proofs.negated(message)), 1)
        self.assertEqual(landing_proofs.negated("It does not on any of its paths fix #43."), [])

    def test_a_plain_claim_passes(self):
        for message in ("Closes #43.", "Fixes #43", "resolved: #43", "Add a thing\n\nCloses #43.\nCloses #44."):
            with self.subTest(message):
                self.assertEqual(landing_proofs.negated(message), [])

    def test_other_repositories_and_urls_are_named_in_full(self):
        for message, issue in (("This does not fix example/ExampleApp#43.", "example/ExampleApp#43"),
                               ("This does not close https://github.com/example/ExampleApp/issues/43.",
                                "example/ExampleApp#43")):
            with self.subTest(message):
                self.assertEqual(landing_proofs.negated(message), [(1, message, issue)])
        self.assertEqual(landing_proofs.negated("Closes example/ExampleApp#43."), [])
        # A #N glued to a name is no reference GitHub acts on, so its claim is none (#384).
        self.assertEqual(landing_proofs.negated("This does not fix example-project#43."), [])
        self.assertEqual(landing_proofs.CLAIM.findall("Closes example-project#43"), [])
        self.assertEqual(landing_proofs.negated("Fixes https://github.com/example/ExampleApp/issues/43"), [])

    def test_what_is_no_claim_passes(self):
        for message in ("Refs #43.", "This does not change #43.", "This leaves #43 open.", "Does not touch fixes in #43.",
                        "Finished without fixing #43.", "Not ready: see #43.", "Refs example/ExampleApp#43, not fixed."):
            with self.subTest(message):
                self.assertEqual(landing_proofs.negated(message), [])

    def test_a_negation_in_an_earlier_clause_passes(self):
        for message in ("The lane did not start, and fixes #43.", "The lane did not start and fixes #43.",
                        "Do not retry; closes #43.", "Do not retry: closes #43.", "Do not retry. Closes #43.",
                        "Do not retry — closes #43.", "Do not retry - closes #43.",
                        "Stop if it cannot run because that fixes #43.", "This is not slow but fixes #43.",
                        "The run (that did not start) fixes #43."):
            with self.subTest(message):
                self.assertEqual(landing_proofs.negated(message), [])

    def test_a_claim_on_its_own_line_passes_after_a_line_that_negates(self):
        for message in ("Do not count a run\n\nCloses #43.", "It does not change the parser\nCloses #43.",
                        "Notes:\n- does not retry\n- fixes #43"):
            with self.subTest(message):
                self.assertEqual(landing_proofs.negated(message), [])

    def test_a_negation_wrapped_onto_the_line_before_is_refused(self):
        self.assertEqual(landing_proofs.negated("Add a thing\n\nThis does not\nfix #43, and adds more."),
                         [(4, "fix #43, and adds more.", "#43")])

    def test_not_only_asserts_the_claim(self):
        for message in ("This not only fixes #43 but adds a test.", "It does not just fix #43."):
            with self.subTest(message):
                self.assertEqual(landing_proofs.negated(message), [])

    def test_each_claim_is_judged_alone(self):
        self.assertEqual([claim[2] for claim in landing_proofs.negated("Fixes #1 and does not close #2.")], ["#2"])
        self.assertEqual([claim[2] for claim in landing_proofs.negated("Does not fix #1 or close #2.")], ["#1", "#2"])
        self.assertEqual(landing_proofs.negated("Closes #1, not #2."), [])

    def test_a_version_number_ends_no_clause(self):
        self.assertEqual(len(landing_proofs.negated("This does not in v1.2 fix #43.")), 1)


class ClaimsBeforeQueued(Fixture):
    """qk land and `qk queue add` refuse a commit message that denies a closing claim before anything is queued
    (historical issue 286)."""
    def worded(self, branch, *messages):
        """A branch of one commit for each message, on origin/main."""
        for index, message in enumerate(messages):
            self.commit(f"{branch}-{index}", branch, start="origin/main" if index == 0 else branch)
            run(self.repo, "git", "commit", "-q", "--amend", "-m", message)
        return run(self.repo, "git", "rev-parse", branch)

    def land(self, branch, **options):
        """(the new entry's ID or None, what qk land said, the error it refused with or None), no worker started."""
        said, error, identifier = io.StringIO(), None, None
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            try: identifier = mq.add(self.repo, branch, **options)
            except mq.Refused as refused: error = str(refused)
        return identifier, said.getvalue(), error

    def test_a_negated_claim_is_refused_naming_the_commit_and_line_and_nothing_is_queued(self):
        tip = self.worded("fix", "Add a thing\n\nSome context.\nThis does not fix #43.")
        with patch.object(mq, "check") as trial, patch.object(mq, "checked_before_running") as unittest_checks:
            identifier, _, error = self.land("fix")
        self.assertIsNone(identifier)
        self.assertEqual(mq.Queue(self.repo).all(), [])
        self.assertEqual(run(self.repo, "git", "for-each-ref", "refs/queuekeeper/queue"), "")
        trial.assert_not_called()
        unittest_checks.assert_not_called()
        self.assertIn(f"{tip[:12]} is not queued", error)
        self.assertIn(f"{tip[:12]} line 4 closes #43: This does not fix #43.", error)
        self.assertIn('"Refs #43"', error)
        self.assertIn('"leaves #43 open"', error)
        self.assertIn("Reword the commit and land it again", error)

    def test_a_plain_claim_is_queued(self):
        # The positive control.
        self.worded("fix", "Add a thing\n\nThe lane did not start, and this is the repair.\n\nCloses #43.")
        identifier, _, error = self.land("fix")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")

    def test_any_commit_of_the_branch_is_read_and_each_finding_named(self):
        self.worded("two", "Add a thing, without fix example/ExampleApp#7.", "Add another\n\nCloses #8.",
                    "Add a third that won't close #9.")
        _, _, error = self.land("two")
        self.assertIn("line 1 closes example/ExampleApp#7:", error)
        self.assertIn("line 1 closes #9:", error)
        self.assertNotIn("closes #8", error)

    def test_a_message_main_already_holds_is_not_read(self):
        self.worded("old", "This does not fix #43.")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.worded("fix", "Add a thing")
        identifier, _, error = self.land("fix")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")

    def test_the_emergency_options_do_not_skip_it(self):
        self.worded("fix", "This does not fix #43.")
        for options in ({"front": True}, {"no_gate": True, "why": "urgent"}):
            with self.subTest(options):
                identifier, _, error = self.land("fix", **options)
                self.assertIsNone(identifier)
                self.assertIn("is not queued", error)
        self.assertEqual(mq.Queue(self.repo).all(), [])

    def test_a_branch_refreshed_by_a_merge_is_read_too(self):
        old = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("other", "other")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("mine", "fix", start=old)
        run(self.repo, "git", "commit", "-q", "--amend", "-m", "This does not fix #43.")
        run(self.repo, "git", "merge", "-q", "--no-edit", "origin/main")
        identifier, _, error = self.land("fix")
        self.assertIsNone(identifier)
        self.assertIn("closes #43: This does not fix #43.", error)

    def test_messages_it_cannot_read_are_refused(self):
        self.worded("fix", "Add a thing")
        with patch.object(mq.landing_proofs, "negated_claims", return_value=None):
            identifier, _, error = self.land("fix")
        self.assertIsNone(identifier)
        self.assertIn("commit messages could not be read", error)


class RewrittenMain(Fixture):
    """qk land and `qk queue add` refuse a branch built on origin/main's history as it was before a rewrite, as git
    filter-repo makes, which would carry that whole history and put back what the rewrite removed
    (vocaro/queuekeeper#287)."""
    def grow_main(self, *names):
        """One commit on origin/main adding each file named, in order."""
        for name in names:
            self.commit(name, "grow")
            run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        run(self.repo, "git", "fetch", "-q", "origin")

    def rewrite_main(self, since=0, drop=".mailmap"):
        """Rewrite origin/main as git filter-repo does: every commit from the since-th, oldest first, made again with
        its dates and message, the first with another author address, and drop left out of every tree, a commit that
        only added it pruned. Returns the old main."""
        run(self.repo, "git", "fetch", "-q", "origin")
        old = run(self.repo, "git", "rev-parse", "origin/main")
        commits = run(self.repo, "git", "rev-list", "--reverse", "origin/main").split()
        index = self.base / "rewrite-index"
        parent = run(self.repo, "git", "rev-parse", f"{commits[since]}^") if since else None
        for number, commit in enumerate(commits[since:]):
            fields = run(self.repo, "git", "log", "-1", "--date=raw",
                         "--format=%an%x1f%ae%x1f%ad%x1f%cn%x1f%ce%x1f%cd", commit).split("\x1f")
            message = subprocess.run(["git", "log", "-1", "--format=%B", commit], cwd=self.repo, check=True,
                                     capture_output=True, text=True).stdout
            alone = {**os.environ, "GIT_INDEX_FILE": str(index)}
            subprocess.run(["git", "read-tree", commit], cwd=self.repo, check=True, env=alone)
            subprocess.run(["git", "rm", "-q", "--cached", "--ignore-unmatch", drop], cwd=self.repo, check=True,
                           env=alone)
            tree = subprocess.run(["git", "write-tree"], cwd=self.repo, check=True, env=alone, capture_output=True,
                                  text=True).stdout.strip()
            if parent and tree == run(self.repo, "git", "rev-parse", f"{parent}^{{tree}}"): continue
            dated = {**os.environ, "GIT_AUTHOR_NAME": fields[0],
                     "GIT_AUTHOR_EMAIL": "rewritten@example.com" if number == 0 else fields[1],
                     "GIT_AUTHOR_DATE": fields[2], "GIT_COMMITTER_NAME": fields[3], "GIT_COMMITTER_EMAIL": fields[4],
                     "GIT_COMMITTER_DATE": fields[5]}
            parent = subprocess.run(["git", "commit-tree", tree, *(["-p", parent] if parent else [])],
                                    cwd=self.repo, check=True, env=dated, input=message, capture_output=True,
                                    text=True).stdout.strip()
        run(self.repo, "git", "push", "-q", "--force", "origin", f"{parent}:refs/heads/main")
        run(self.repo, "git", "fetch", "-q", "origin")
        return old

    def land(self, branch):
        """(the new entry's ID or None, the Refused it raised or None), no worker started."""
        identifier, error = None, None
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            try: identifier = mq.add(self.repo, branch)
            except mq.Refused as refused: error = refused
        return identifier, error

    def test_a_branch_on_the_old_history_is_refused_with_the_rebase_that_moves_its_own_commits(self):
        self.grow_main("one", ".mailmap", "two", "three")
        self.commit("mine-1", "stale")
        own = self.commit("mine-2", "stale", start="stale")
        old = self.rewrite_main()
        newest = run(self.repo, "git", "rev-parse", old)
        mailmap = run(self.repo, "git", "log", "--format=%H", "-1", old, "--", ".mailmap")
        with patch.object(mq, "check") as trial, patch.object(mq, "linear") as replay:
            identifier, error = self.land("stale")
        trial.assert_not_called()
        replay.assert_not_called()
        self.assertIsNone(identifier)
        self.assertEqual(mq.Queue(self.repo).all(), [])
        words = str(error)
        self.assertIn(f"{own[:12]} is not queued: it is built on origin/main's history as it was before a rewrite", words)
        # start, one, two and three are copies; the .mailmap commit, pruned by the rewrite, is on main in no form.
        self.assertIn("4 of its 7 commits that origin/main lacks are old copies", words)
        self.assertIn(f"Its own work is the 2 commits after {newest[:12]}, the newest copy", words)
        command = ["git", "rebase", "--onto", "origin/main", newest, "stale"]
        self.assertIn(f"`{shlex.join(command)}`", words)
        self.assertIn(f"1 commit among the old history is on origin/main in no form", words)
        self.assertIn(f"{mailmap[:12]} Add .mailmap", words)
        advice = error.recovery
        self.assertEqual((advice["reasonCode"], advice["responsibleParty"], advice["action"], advice["retryable"]),
                         ("rewritten-main", "session", "rebase", True))
        self.assertEqual(advice["suggestedCommands"], [command])
        # The suggested rebase moves the branch's own commits alone, which then queue, without .mailmap.
        run(self.repo, *command)
        self.assertNotIn(".mailmap", run(self.repo, "git", "ls-tree", "--name-only", "stale").split())
        self.assertEqual(run(self.repo, "git", "rev-list", "--count", "origin/main..stale"), "2")
        identifier, error = self.land("stale")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], mq.QUEUED)

    def test_a_rewrite_partway_down_main_is_found_from_the_fork(self):
        self.grow_main("one", "two", "three", "four", "five")
        self.commit("mine", "stale")
        self.rewrite_main(since=2)
        _, error = self.land("stale")
        self.assertIsInstance(error, mq.Refused)
        self.assertIn("4 of its 5 commits that origin/main lacks are old copies", str(error))
        self.assertNotIn("in no form", str(error))

    def test_a_branch_of_old_history_alone_is_told_it_has_nothing_to_land(self):
        self.grow_main("one", "two", "three")
        run(self.repo, "git", "checkout", "-q", "-B", "old", "origin/main")
        newest = run(self.repo, "git", "rev-parse", "old")
        self.rewrite_main()
        _, error = self.land("old")
        self.assertIn(f"It holds nothing after {newest[:12]}, the newest copy, so it has nothing of its own", str(error))
        self.assertEqual(mq.Queue(self.repo).all(), [])

    def test_an_ordinary_branch_is_queued(self):
        # Negative control.
        self.grow_main("one", "two")
        self.commit("mine", "fresh")
        identifier, error = self.land("fresh")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], mq.QUEUED)

    def test_a_long_lived_branch_far_behind_main_is_queued(self):
        # Negative control: many commits of its own, and a fork far down main.
        self.commit("mine-0", "long")
        for number in range(1, 12): self.commit(f"mine-{number}", "long", start="long")
        self.grow_main(*(f"main-{number}" for number in range(8)))
        identifier, error = self.land("long")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], mq.QUEUED)

    def test_a_branch_whose_commits_main_already_has_replayed_is_queued(self):
        # Negative control: commits main has as cherry-picks, or as the queue's own replay of an earlier landing of
        # this branch, carry new committer dates, so they are no rewrite's copies.
        self.grow_main("one")
        picked = [self.commit("mine-0", "picked")]
        for number in range(1, 5): picked.append(self.commit(f"mine-{number}", "picked", start="picked"))
        run(self.repo, "git", "checkout", "-q", "-B", "landing", "origin/main")
        self.commit("other", "landing", start="landing")
        later = {**os.environ, "GIT_COMMITTER_DATE": "2000000000 +0000"}
        subprocess.run(["git", "cherry-pick", *picked[:4]], cwd=self.repo, check=True, env=later, capture_output=True)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        identifier, error = self.land("picked")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], mq.QUEUED)

    def test_fewer_copies_than_the_floor_are_queued(self):
        # Negative control: a couple of commits picked onto main within the second keep their dates, but are too few.
        self.grow_main("one")
        picked = [self.commit("mine-0", "few")]
        for number in range(1, 4): picked.append(self.commit(f"mine-{number}", "few", start="few"))
        # On another commit of main's, so that a pick with every date kept is a new commit, not the same one.
        run(self.repo, "git", "checkout", "-q", "-B", "landing", "origin/main")
        self.commit("other", "landing", start="landing")
        for commit in picked[:mq.REWRITTEN_COPIES - 1]:
            subprocess.run(["git", "cherry-pick", commit], cwd=self.repo, check=True, env={
                **os.environ, "GIT_COMMITTER_DATE": run(self.repo, "git", "log", "-1", "--format=%cd", "--date=raw",
                                                        commit)}, capture_output=True)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        _, copies = mq.old_copies(self.repo, run(self.repo, "git", "rev-parse", "few"))
        self.assertEqual(len(copies), mq.REWRITTEN_COPIES - 1)
        identifier, error = self.land("few")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], mq.QUEUED)


class AddOnlyJson(Fixture):
    land = CheckedWhenQueued.land
    PATH = "scripts/test-classes.json"
    START = '{"classes": {"old": "model"}, "version": 1}\n'

    def configure(self, path=None, keys=("classes",)):
        config = self.config()
        config["queue"]["addOnlyJson"] = {path or self.PATH: list(keys)}
        self.publish(config)
        return config

    def main_json(self):
        run(self.repo, "git", "fetch", "-q", "origin")
        return run(self.repo, "git", "show", f"origin/main:{self.PATH}")

    def variants(self, one, two, *, configured=True):
        if configured:
            self.configure()
        self.commit(self.PATH, "start", self.START)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        for name, contents in (("one", one), ("two", two)):
            self.commit(self.PATH, name, contents)
        return self.add("one")[0]

    def test_trial_and_round_settle_distinct_new_keys_in_one_gate(self):
        first = self.variants(self.START.replace('"old"', '"new-one": "ui", "old"'),
                              self.START.replace('"old"', '"new-two": "model", "old"'))
        second, said, error = self.land("two")
        self.assertIsNone(error)
        self.assertIn(f"kept JSON key additions from both sides of {self.PATH}", said)
        self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(entry)["state"] for entry in (first, second)], ["landed"] * 2)
        self.assertEqual(self.gates(), 1)
        self.assertEqual(json.loads(self.main_json()),
                         {"classes": {"old": "model", "new-one": "ui", "new-two": "model"}, "version": 1})
        self.assertIn(self.PATH, self.state(second)["kept"][0])

    def test_different_values_for_one_new_key_name_it_in_trial_and_send_back(self):
        first = self.variants(self.START.replace('"old"', '"new": "ui", "old"'),
                              self.START.replace('"old"', '"new": "model", "old"'))
        second, _, error = self.land("two")
        self.assertIsNone(second)
        self.assertIn(f'{self.PATH} (both sides add JSON key "new" with different values)', error)
        second, = self.add("two", checked=False)
        self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(first)["state"], "landed")
        self.assertEqual(self.state(second)["state"], "conflict")
        self.assertIn('JSON key "new" with different values', self.state(second)["why"])

    def test_the_same_new_key_on_two_unrelated_lines_is_checked_after_git_merges(self):
        self.configure()
        start = """{
  "classes": {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4
  }
}
"""
        self.commit(self.PATH, "start", start)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit(self.PATH, "one", start.replace('    "one"', '    "new": 5,\n    "one"'))
        self.commit(self.PATH, "dispute", start.replace('    "four"', '    "new": 6,\n    "four"'))
        self.commit(self.PATH, "same", start.replace('    "four"', '    "new": 5,\n    "four"'))
        first, = self.add("one")
        refused, _, error = self.land("dispute")
        self.assertIsNone(refused)
        self.assertIn(f"conflicts with {first}", error)
        self.assertIn('JSON key "new" with different values', error)
        second, _, error = self.land("same")
        self.assertIsNone(error)
        self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(entry)["state"] for entry in (first, second)], ["landed"] * 2)
        self.assertEqual(self.main_json().count('"new": 5'), 1)

    def test_a_branch_cannot_declare_a_path_to_settle_its_own_conflict(self):
        first = self.variants(self.START.replace('"old"', '"new-one": "ui", "old"'),
                              self.START.replace('"old"', '"new-two": "model", "old"'), configured=False)
        config = self.config()
        config["queue"]["addOnlyJson"] = {self.PATH: ["classes"]}
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", "queuekeeper.json")
        run(self.repo, "git", "commit", "--amend", "--no-edit")
        refused, _, error = self.land("two")
        self.assertIsNone(refused)
        self.assertIn(f"conflicts with {first}", error)
        self.assertNotIn("JSON key", error)

    def test_additions_do_not_settle_edits_removals_or_malformed_objects(self):
        self.configure()
        self.commit(self.PATH, "start", self.START)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit(self.PATH, "one", self.START.replace('"old"', '"new": "ui", "old"'))
        first, = self.add("one")
        for index, contents in enumerate((
                self.START.replace('"old": "model"', '"old": "edited"'),
                self.START.replace('"old": "model"', ''),
                self.START.replace('"old"', '"duplicate": 1, "duplicate": 2, "old"'),
                self.START.replace('"old"', '"invalid": Infinity, "old"'),
                self.START.replace('"version": 1', '"version": 2').replace('"old"', '"other": 0, "old"'),
                self.START.removesuffix('}\n'))):
            with self.subTest(contents=contents):
                name = f"branch-{index}"
                self.commit(self.PATH, name, contents)
                refused, _, error = self.land(name)
                self.assertIsNone(refused)
                self.assertIn(f"conflicts with {first}", error)

    def test_root_objects_keep_numbers_and_the_ahead_files_format(self):
        base = b'{"old":-1.0000000000000000001e-1000}\r\n'
        ahead = b'{"one":null,"old":-1.0000000000000000001e-1000}\r\n'
        edited = b'{"old":-1.0000000000000000002e-1000,"two":true}\r\n'
        incoming = b'{"old":-1.0000000000000000001e-1000,"two":0.10000000000000001}\r\n'
        self.assertEqual(mq.add_only_json.merge(base, ahead, edited, []), (None, None))
        self.assertEqual(mq.add_only_json.merge(base, ahead, incoming, []),
                         (b'{"one":null,"old":-1.0000000000000000001e-1000,"two":0.10000000000000001}\r\n', None))

    def test_setting_paths_and_object_keys_agree_with_the_schema(self):
        schema = json.loads((ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        setting = schema["properties"]["queue"]["properties"]["addOnlyJson"]
        self.assertEqual(setting["propertyNames"]["pattern"], "^" + configuration.ADD_ONLY_JSON_PATH.pattern + "$")
        self.assertEqual(setting["additionalProperties"]["items"]["type"], "string")
        config = self.configure(keys=())
        self.assertEqual(configuration.parse(json.dumps(config))["queue"]["addOnlyJson"], {self.PATH: []})
        for added in ([], {"../test.json": []}, {"folder//test.json": []}, {"/tmp/test.json": []},
                      {"folder/./test.json": []}, {"test": []}, {"test.json": "classes"}, {"test.json": [1]}):
            config["queue"]["addOnlyJson"] = added
            with self.subTest(added=added), self.assertRaisesRegex(ValueError, "queue.addOnlyJson"):
                configuration.parse(json.dumps(config))


class LandedCommits(Fixture):
    """Each entry records and prints its own commit on main, not the batch's tip."""

    def on_main(self, subject):
        run(self.repo, "git", "fetch", "-q", "origin")
        return run(self.repo, "git", "log", "--format=%H", "-1", f"--grep=^{subject}$", "origin/main")

    def tip(self):
        run(self.repo, "git", "fetch", "-q", "origin")
        return run(self.repo, "git", "rev-parse", "origin/main")

    def waited(self, identifier):
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(mq.wait(self.repo, identifier), 0)
        return said.getvalue()

    def test_a_single_entry_is_the_tip(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        self.work()
        entry, tip = self.state(identifier), self.tip()
        self.assertEqual((entry["landedAs"], entry["landedTip"]), (tip, tip))
        self.assertEqual(entry["landedCommits"], 1)
        said = self.waited(identifier)
        self.assertEqual(said.rsplit("landed: ", 1)[1].strip(), tip)
        self.assertIn(f"-> {tip[:12]}\n", said)
        self.assertNotIn("batch tip", said)
        self.assertNotIn("commits)", said)

    def test_an_entry_below_the_tip_names_its_own_commit_and_the_tip(self):
        self.commit("a", "a"); self.commit("b", "b"); self.commit("c", "c")
        first, middle, last = self.add("a", "b", "c")
        self.work()
        tip = self.tip()
        for identifier, subject in ((first, "Add a"), (middle, "Add b"), (last, "Add c")):
            entry = self.state(identifier)
            self.assertEqual(entry["landedAs"], self.on_main(subject))
            self.assertEqual(entry["landedTip"], tip)
        own = self.state(first)["landedAs"]
        self.assertNotEqual(own, tip)  # the bug: every entry named the tip
        said = self.waited(first)
        self.assertEqual(said.rsplit("landed: ", 1)[1].strip(), own)
        self.assertIn(f"-> {own[:12]}, in batch tip {tip[:12]}", said)
        # The control: the entry whose commit is the tip says nothing of a batch tip.
        said = self.waited(last)
        self.assertEqual(said.rsplit("landed: ", 1)[1].strip(), tip)
        self.assertNotIn("batch tip", said)

    def test_a_multi_commit_entry_names_its_last_commit_and_counts_them(self):
        self.commit("m1", "multi")
        for name in ("m2", "m3"):
            (self.repo / name).write_text("x")
            run(self.repo, "git", "add", name)
            run(self.repo, "git", "commit", "-qm", f"Add {name}")
        self.commit("z", "z")
        multi, single = self.add("multi", "z")
        self.work()
        tip, entry = self.tip(), self.state(multi)
        self.assertEqual(entry["landedAs"], self.on_main("Add m3"))
        self.assertEqual(entry["landedCommits"], 3)
        self.assertEqual(run(self.repo, "git", "rev-list", "--count", f"{self.on_main('Add m1')}^..{entry['landedAs']}"),
                         "3")
        said = self.waited(multi)
        self.assertIn(f"-> {entry['landedAs'][:12]} (3 commits), in batch tip {tip[:12]}", said)
        self.assertEqual(said.rsplit("landed: ", 1)[1].strip(), entry["landedAs"])
        # The control: a one-commit entry gives no count.
        self.assertEqual(self.state(single)["landedAs"], tip)
        self.assertNotIn("commits)", self.waited(single))

    def test_commits_main_already_had_leave_the_tip(self):
        worker = mq.Worker.__new__(mq.Worker)
        worker.checkout = self.repo
        base = run(self.repo, "git", "rev-parse", "origin/main")
        tip = self.commit("a", "a")
        other = self.commit("b", "b")
        # An entry none of whose commits base..tip holds is left out, and records the tip.
        own = worker.landed([{"id": "a", "commits": [tip]}, {"id": "b", "commits": [other]}], base, tip)
        self.assertEqual(own, {"a": (tip, 1)})


class ReplacedCommits(Fixture):
    """A branch commit the queue replays under a new hash is kept by a ref on origin, and its record and qk land's
    output map it to the commit main holds (#368)."""

    def setUp(self):
        super().setUp()
        self.kept_push.stop()  # the refs' real push, which Fixture leaves out

    def kept_on_origin(self):
        return run(self.origin, "git", "for-each-ref", "--format=%(refname) %(objectname)", mq.LANDED_REF).splitlines()

    def move_main(self):
        self.commit("elsewhere", "elsewhere")
        run(self.repo, "git", "push", "-q", "origin", "elsewhere:main")

    def waited(self, identifier):
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(mq.wait(self.repo, identifier), 0)
        return said.getvalue()

    def test_a_replayed_entry_keeps_each_old_commit_on_origin_and_maps_it(self):
        first = self.commit("a1", "a")
        (self.repo / "a2").write_text(first + "\n")
        run(self.repo, "git", "add", "a2")
        run(self.repo, "git", "commit", "-qm", "Add a2")
        second = run(self.repo, "git", "rev-parse", "HEAD")
        self.move_main()
        [identifier] = self.add("a")
        self.work()
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "landed")
        run(self.repo, "git", "fetch", "-q", "origin")
        new_first = run(self.repo, "git", "rev-parse", f"{entry['landedAs']}^")
        self.assertEqual(entry["replaced"], [
            {"commit": first, "landedAs": new_first, "ref": f"{mq.LANDED_REF}{first}"},
            {"commit": second, "landedAs": entry["landedAs"], "ref": f"{mq.LANDED_REF}{second}"}])
        self.assertNotIn(first, (new_first, entry["landedAs"]))
        self.assertEqual(entry["replacedRefs"], {"remote": "origin", "pushed": True})
        self.assertEqual(sorted(self.kept_on_origin()),
                         sorted(f"{mq.LANDED_REF}{commit} {commit}" for commit in (first, second)))
        found = agent_results.lookup(mq.Queue(self.repo), identifier)
        self.assertEqual((found["replaced"], found["replacedRefs"]), (entry["replaced"], entry["replacedRefs"]))
        said = self.waited(identifier)
        self.assertIn(f"replaced: {first} -> {new_first}, kept as {mq.LANDED_REF}{first}", said)
        self.assertNotIn("replaced refs not on", said)
        self.assertEqual(said.rsplit("landed: ", 1)[1].strip(), entry["landedAs"])
        # qk land's branch deletion and qk queue reclaim touch only branches: the kept refs stay.
        with contextlib.redirect_stdout(io.StringIO()):
            mq.reclaim(self.repo)
        self.assertEqual(run(self.repo, "git", "rev-parse", f"{mq.LANDED_REF}{first}"), first)

        # Fetch through Git's transport so cloning does not copy the bare origin's object store wholesale.
        fresh = self.base / "fresh"
        run(self.base, "git", "clone", "-q", "--no-local", "--branch", "main", str(self.origin), str(fresh))
        cited = run(fresh, "git", "show", "HEAD:a2")
        self.assertEqual(cited, first)
        with self.assertRaises(subprocess.CalledProcessError):
            run(fresh, "git", "cat-file", "-e", f"{cited}^{{commit}}")
        ref = entry["replaced"][0]["ref"]
        run(fresh, "git", "fetch", "-q", "origin", f"{ref}:{ref}")
        self.assertEqual(run(fresh, "git", "rev-parse", f"{cited}^{{commit}}"), first)
        self.assertEqual(run(fresh, "git", "rev-parse", ref), first)
        self.assertEqual(run(fresh, "git", "rev-parse", "HEAD^"), new_first)

    def test_an_entry_landing_under_its_own_hashes_keeps_no_ref(self):
        fixed = {"GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}
        with patch.dict(os.environ, fixed):
            own = self.commit("a", "a")
            [identifier] = self.add("a")
            self.work()
        entry = self.state(identifier)
        self.assertEqual((entry["state"], entry["landedAs"]), ("landed", own))  # the control: no replay
        self.assertNotIn("replaced", entry)
        self.assertNotIn("replacedRefs", entry)
        self.assertEqual(self.kept_on_origin(), [])
        self.assertEqual(agent_results.lookup(mq.Queue(self.repo), identifier)["replaced"], [])
        self.assertNotIn("replaced", self.waited(identifier))

    def test_a_refused_ref_push_is_reported_and_the_landing_stands(self):
        old = self.commit("a", "a")
        self.move_main()
        hook = self.origin / "hooks/pre-receive"
        hook.write_text('#!/bin/sh\nwhile read old new ref; do case "$ref" in refs/queuekeeper/*) '
                        'echo no refs here >&2; exit 1;; esac; done\n')
        host_isolation.executable(hook)
        [identifier] = self.add("a")
        self.work()
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "landed")
        run(self.repo, "git", "fetch", "-q", "origin")
        self.assertEqual(run(self.repo, "git", "rev-parse", "origin/main"), entry["landedAs"])
        self.assertEqual(entry["replaced"], [{"commit": old, "landedAs": entry["landedAs"],
                                              "ref": f"{mq.LANDED_REF}{old}"}])
        self.assertFalse(entry["replacedRefs"]["pushed"])
        self.assertIn("no refs here", entry["replacedRefs"]["error"])
        self.assertEqual(self.kept_on_origin(), [])
        # The ref is still kept here, for a push by hand.
        self.assertEqual(run(self.repo, "git", "rev-parse", f"{mq.LANDED_REF}{old}"), old)
        said = self.waited(identifier)
        self.assertIn("replaced refs not on origin", said)
        self.assertIn("no refs here", said)
        self.assertEqual(said.rsplit("landed: ", 1)[1].strip(), entry["landedAs"])


class PassedThroughAHold(Fixture):
    """A batch whose lanes passed keeps that verdict through a hold its push meets, and the next worker pushes
    it without gating the same tree again."""
    def refused(self, *branches):
        """Queue branches and run a worker whose push the remote refuses, as GitHub's SSH did on 2026-11-04."""
        ids = self.add(*branches)
        # Every try, past the retries a refused key has, on a remote that is not GitHub's.
        with self.remote_says(REFUSED["ssh key"], range(1, 99), "push"), patch("builtins.print"):
            self.assertEqual(self.work(), 1)
        return ids

    def resume(self):
        """`qk queue resume` with its worker run here, in the foreground."""
        mq.Queue(self.repo).hold_file.unlink()
        with patch("builtins.print"): return self.work()

    def test_a_refused_push_keeps_the_pass_and_resume_pushes_it_without_a_gate(self):
        self.commit("a", "a"); self.commit("b", "b")
        with patch.object(mq, "gate_toolkit", return_value="a" * 40):
            ids = self.refused("a", "b")
        self.assertEqual([self.state(i)["state"] for i in ids], ["passed"] * 2)
        verdict = self.state(ids[0])["passed"]
        self.assertEqual(verdict["batch"], ids)
        self.assertEqual(verdict["base"], run(self.repo, "git", "rev-parse", "origin/main"))
        held = mq.Queue(self.repo).held()
        self.assertIn("Permission denied (publickey)", held)
        self.assertIn(f"passed {verdict['head'][:12]} on {verdict['base'][:12]} (2 entries)", held)
        self.assertIn("lands it without gating it again", mq.describe(self.state(ids[0])))
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.resume(), 0)
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed"] * 2)
        self.assertEqual(self.gates(), 1)
        # The batch's tip is the commit that passed; each entry, pushed by a worker that picked nothing, its own (#184).
        self.assertEqual([self.state(i)["landedTip"] for i in ids], [verdict["head"]] * 2)
        self.assertEqual(self.state(ids[1])["landedAs"], verdict["head"])
        self.assertEqual(self.state(ids[0])["landedAs"], run(self.repo, "git", "rev-parse", f"{verdict['head']}^"))
        self.assertLessEqual({"a", "b"}, self.main_files())
        # The landed entries still record the gate that passed them, for its budget.
        self.assertEqual(self.state(ids[0])["gate"], verdict["gate"])
        self.assertEqual(verdict["gateExecution"],
                         {"gate": {"testedRevision": verdict["head"], "toolkitRevision": "a" * 40}})
        self.assertEqual(self.state(ids[0])["gateExecution"], verdict["gateExecution"])

    def test_without_a_pass_the_next_worker_gates_again(self):
        """Negative control: a batch a worker left testing was never judged, so it is gated again."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        queue = mq.Queue(self.repo)
        queue.mark([queue.read(identifier)], "testing")
        with patch("builtins.print"): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 1)

    def test_main_moving_by_files_no_lane_reads_carries_the_pass_over(self):
        self.commit("a", "a")
        [identifier] = self.refused("a")
        self.commit("records/note", "other")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.assertEqual(self.resume(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        self.assertLessEqual({"a", "records"}, self.main_files())

    def test_main_moving_by_files_a_lane_reads_gates_again(self):
        self.commit("a", "a")
        [identifier] = self.refused("a")
        first = self.state(identifier)["passed"]
        self.commit("other", "other")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.assertEqual(self.resume(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 2)
        # What landed is the pass of the second gate, on the main that moved.
        self.assertNotEqual(self.state(identifier)["passed"]["base"], first["base"])
        self.assertEqual(self.state(identifier)["landedAs"], self.state(identifier)["passed"]["head"])

    def test_an_entry_removed_during_the_hold_gates_what_is_left(self):
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.refused("a", "b")
        with patch("builtins.print"): mq.remove(mq.Queue(self.repo), ids[0])
        self.assertEqual(self.resume(), 0)
        self.assertEqual(self.state(ids[1])["state"], "landed")
        self.assertEqual(self.gates(), 2)
        self.assertNotIn("a", self.main_files())

    def test_a_branch_added_again_during_the_hold_gates_again(self):
        self.commit("a", "a")
        [first] = self.refused("a")
        self.commit("a2", "a", start="a")
        [second] = self.add("a")
        self.assertEqual(self.state(first)["state"], "removed")
        self.assertEqual(self.resume(), 0)
        self.assertEqual(self.state(second)["state"], "landed")
        self.assertEqual(self.gates(), 2)
        self.assertLessEqual({"a", "a2"}, self.main_files())

    def test_an_entry_added_during_the_hold_waits_for_the_next_round(self):
        self.commit("a", "a")
        [first] = self.refused("a")
        self.commit("b", "b")
        [second] = self.add("b")
        self.assertEqual(self.resume(), 0)
        self.assertEqual([self.state(first)["state"], self.state(second)["state"]], ["landed", "landed"])
        # One gate for a, before the hold, and one for b after it.
        self.assertEqual(self.gates(), 2)
        self.assertEqual(self.state(first)["landedAs"], self.state(first)["passed"]["head"])

    def test_a_push_that_went_through_before_the_worker_died_lands_as_it_is(self):
        self.commit("a", "a")
        [identifier] = self.refused("a")
        head = self.state(identifier)["passed"]["head"]
        run(self.repo, "git", "push", "-q", "--no-verify", "origin", f"{head}:refs/heads/main")
        self.assertEqual(self.resume(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        self.assertEqual(run(self.repo, "git", "rev-parse", "origin/main"), head)

    def test_a_commit_that_is_gone_gates_again(self):
        self.commit("a", "a")
        [identifier] = self.refused("a")
        queue = mq.Queue(self.repo)
        entry = queue.read(identifier)
        entry["passed"]["head"] = "0" * 40
        queue.save(entry)
        self.assertEqual(self.resume(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 2)


class WaitFollows(Fixture):
    """`qk land --wait` and `qk queue wait` say each change of their entry's situation once, by the round's account,
    and a heartbeat while nothing changes; their result lines and exit statuses stay as they were
    (vocaro/queuekeeper#41)."""
    MAC = "worker"
    # When the rounds of these tests are looked at: each began 125 s before it, and its gate 65 s.
    NOW = 1_800_000_000.0

    @staticmethod
    def round(queue, name, entries, gates, bisect=None, started=None):
        def change(state):
            state.clear()
            state.update(round=name, started=started or WaitFollows.NOW - 125, entries=entries, gates=gates,
                         bisect=bisect)
        queue.note(change)

    @staticmethod
    def gate(entries, mac=None, waiting=None, kind=None):
        return {"lane": "gate", "began": WaitFollows.NOW - 65, "entries": entries, "mac": mac, "waiting": waiting,
                "waitingKind": kind, "log": "/logs/round-gate.log"}

    def test_each_change_is_one_line_and_the_result_lines_stay(self):
        self.commit("a", "a"); self.commit("b", "b")
        a, b = self.add("a", "b")
        queue = mq.Queue(self.repo)
        self.round(queue, "R1", [a], {"batch": self.gate([a], self.MAC)})
        # Each poll moves the round one step; one step changes nothing, and a wait says nothing of it.
        steps = [lambda: None,
                 lambda: self.round(queue, "R2", [b], {"batch": self.gate([b])}),
                 lambda: self.round(queue, "R2", [b], {"batch": self.gate([b], self.MAC)}),
                 lambda: self.round(queue, "R2", [b], {"older half": self.gate([b], self.MAC)},
                                    bisect={"suspects": 2, "older": 1, "newer": 1}),
                 lambda: queue.settle(self.state(b), mq.FAILED, why="its gate failed")]
        slept = []
        def poll():
            slept.append(mq.POLL)
            steps[len(slept) - 1]()
        with patch.object(mq.Queue, "start"), patch.object(mq.Queue, "working", return_value=True), \
                patch.object(mq.time, "time", return_value=self.NOW), \
                patch.object(mq, "landing_estimates", wraps=mq.landing_estimates) as estimates, \
                LandWaitsForAhead.polls(poll), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(mq.wait(self.repo, b), 1)
        lines = said.getvalue().splitlines()
        unknown = "; landing estimate unknown: the running round recorded no workload to compare"
        self.assertEqual(lines[:4], [
            f"{b} waits behind round R1 ({a}), which has run 2m05s{unknown}",
            f"{b} is in round R2, 1 entry, whose gate runs: gate lane on no Mac yet{unknown}",
            f"{b} is in round R2, 1 entry, whose gate runs: gate lane on {self.MAC}{unknown}",
            f"{b} had its batch halved after a failure: the older half of round R2, 1 entry of 2: gate lane on "
            f"{self.MAC}; landing estimate unknown: a bisect is under way, whose rounds depend on which entries fail"])
        # The silent poll asks for no estimate. The result stays exactly as before.
        self.assertEqual(estimates.call_count, 4)
        self.assertEqual(lines[4:], mq.describe(self.state(b)).splitlines())

    def test_queue_wait_follows_each_entry_it_waits_for(self):
        self.commit("a", "a"); self.commit("b", "b")
        a, b = self.add("a", "b")
        queue = mq.Queue(self.repo)
        workload = mq.landing_estimate.workload(self.config(), ["gate"])
        self.round(queue, "R1", [a], {"batch": self.gate([a], self.MAC)})
        queue.note(lambda state: state.update(workload=workload))
        for seconds in (200, 210, 220, 230, 240):
            mq.events.emit(queue.directory, "batch.passed", workload=workload, mac=self.MAC, roundSeconds=seconds)
        def poll():
            for identifier in (a, b): queue.settle(self.state(identifier), mq.FAILED, why="its gate failed")
        with patch.object(mq.Queue, "start"), patch.object(mq.Queue, "working", return_value=True), \
                patch.object(mq.time, "time", return_value=self.NOW), \
                patch.object(mq, "landing_estimates", wraps=mq.landing_estimates) as estimates, \
                LandWaitsForAhead.polls(poll), contextlib.redirect_stdout(io.StringIO()) as said:
            expected = {entry["id"]: mq.landing_estimate.words(entry["landingEstimate"], self.NOW)
                        for entry in mq.snapshot(self.repo)["waiting"]}
            estimates.reset_mock()
            self.assertEqual(mq.wait_for(self.repo, [a, b]), 1)
        self.assertEqual(said.getvalue().splitlines()[:2], [
            f"{a} is in round R1, 1 entry, whose gate runs: gate lane on {self.MAC}; {expected[a]}",
            f"{b} waits behind round R1 ({a}), which has run 2m05s; {expected[b]}"])
        self.assertIn("lands in roughly 1m to 2m (about", expected[a])
        self.assertIn("lands in roughly 5m to 6m (about", expected[b])
        estimates.assert_called_once()

    def test_a_heartbeat_while_nothing_changes_says_what_status_shows(self):
        self.commit("a", "a"); self.commit("b", "b")
        a, b = self.add("a", "b")
        queue = mq.Queue(self.repo)
        waiting = "admission on worker: its one-minute load 239 is past the busy limit"
        self.round(queue, "R1", [a], {"batch": self.gate([a], self.MAC, waiting, mq.lane_wait.ADMISSION)})
        now = [1000.0]
        follow = mq.Follow(b, clock=lambda: now[0])
        def look(seconds):
            now[0] += seconds
            return follow.look(queue, self.state(b), queue.round_state(), self.NOW)
        first = look(0)
        self.assertEqual(first, f"{b} waits behind round R1 ({a}), which has run 2m05s")
        self.assertIsNone(look(mq.HEARTBEAT - 1))
        beat = look(1)
        self.assertTrue(beat.startswith(f"heartbeat: {b} waits behind round R1 ({a}), which has run 2m05s; "
                                        f"round R1: 1 entry; batch ({a}): gate lane on {self.MAC}, running 1m05s; "
                                        f"waiting: {waiting}"), beat)
        self.assertNotIn("log:", beat)
        self.assertIsNone(look(60))
        # A change is said at once, and a situation already said is not said again, but in a heartbeat.
        self.round(queue, "R2", [b], {"batch": self.gate([b], self.MAC)})
        self.assertEqual(look(1), f"{b} is in round R2, 1 entry, whose gate runs: gate lane on {self.MAC}")
        self.round(queue, "R1", [a], {"batch": self.gate([a], self.MAC, waiting, mq.lane_wait.ADMISSION)})
        self.assertIsNone(look(1))
        self.assertTrue(look(mq.HEARTBEAT).startswith(f"heartbeat: {b} waits behind round R1"))
        # With no worker, and once passed.
        self.assertEqual(follow.look(queue, self.state(b), None), f"{b} is queued, and no worker runs yet: the wait "
                                                                    "starts one")
        self.assertEqual(follow.look(queue, {**self.state(b), "state": mq.PASSED}, queue.round_state()),
                         f"{b} passed its gate and waits for the push")
        # Its own round, halved, before its gate starts.
        self.round(queue, "R3", [b], {}, bisect={"suspects": 4, "older": 1, "newer": 3})
        self.assertEqual(look(1), f"{b} had its batch halved after a failure: the older half of round R3, 1 entry of "
                                  "4, whose gate has not started")

    def test_a_gate_that_failed_is_said_as_its_failed_tests_rerun_and_never_as_not_started(self):
        # On 2026-11-13 a round's flaky test was rerun alone for minutes, rerun 2 waiting for admission, while the
        # wait said its gate had not started (vocaro/queuekeeper#41).
        self.commit("a", "a")
        [a] = self.add("a")
        queue = mq.Queue(self.repo)
        test, record = "test_x.X.test_y", self.base / "rerun-wait.json"
        # A wait record counts from when the rerun began, by the clock it was written by.
        at = time.time()
        failure = {"lane": "gate", "entries": [a], "log": "/logs/R1-gate.log", "since": at - 30}
        self.round(queue, "R1", [a], {})
        queue.note(lambda state: state.update(failure=dict(failure)))
        now = [1000.0]
        follow = mq.Follow(a, clock=lambda: now[0])
        def look(seconds=1):
            now[0] += seconds
            return follow.look(queue, self.state(a), mq.rerun_waits(queue.round_state()), at)
        def failed(**fields):
            queue.note(lambda state: state["failure"].update(fields))
        self.assertEqual(look(), f"{a} is in round R1, 1 entry, whose gate failed in its gate lane: the worker reads its failure to "
                                 "tell a flake from a real one; see /logs/R1-gate.log")
        failed(tests=[test, "test_x.X.test_z"], reruns=mq.RERUNS)
        self.assertEqual(look(), f"{a} is in round R1, 1 entry, whose gate failed in its gate lane: 2 failed tests, {test}, "
                                 f"test_x.X.test_z, to rerun alone up to {mq.RERUNS} times, which wait to start; see "
                                 "/logs/R1-gate.log")
        self.assertIsNone(look())
        failed(test=test, number=1, attempt=2, rerunLog="/logs/R1-rerun-1-2.log", began=at - 50,
               waitRecord=str(record))
        self.assertEqual(look(), f"{a} is in round R1, 1 entry, whose gate failed in its gate lane: rerunning {test} alone, rerun "
                                 f"2 of {mq.RERUNS}, test 1 of 2; see /logs/R1-rerun-1-2.log")
        # The rerun's admission writes what it waits for to the record the failure names: said once, as a change.
        with patch.dict(os.environ, {mq.lane_wait.VARIABLE: str(record)}):
            mq.lane_wait.waiting(mq.lane_wait.ADMISSION, "a whole-host gate of another project holds this Mac")
        self.assertEqual(look(), f"{a} is in round R1, 1 entry, whose gate failed in its gate lane: rerunning {test} alone, rerun "
                                 f"2 of {mq.RERUNS}, test 1 of 2; waiting: admission on this Mac: a whole-host gate of "
                                 "another project holds this Mac; see /logs/R1-rerun-1-2.log")
        self.assertIsNone(look())
        beat = look(mq.HEARTBEAT)
        self.assertTrue(beat.startswith(f"heartbeat: {a} is in round R1"), beat)
        self.assertIn(f"failed gate ({a}): gate lane failed; rerunning {test} alone, rerun 2 of {mq.RERUNS}, test 1 of "
                      "2, running 50s; waiting: admission on this Mac", beat)
        self.assertNotIn("has not started", beat)
        # Status shows it too, with both logs, and --json has the record, with what the rerun waits for.
        lines = mq.round_lines(mq.rerun_waits(queue.round_state()), at)
        self.assertIn("    log: /logs/R1-gate.log\n    rerun log: /logs/R1-rerun-1-2.log", lines[-1])
        with patch.object(mq.Queue, "working", return_value=True):
            state = mq.snapshot(self.repo)
        self.assertEqual(state["round"]["failure"]["test"], test)
        self.assertIn("a whole-host gate of another project", state["round"]["failure"]["waiting"])


if __name__ == "__main__":
    unittest.main()

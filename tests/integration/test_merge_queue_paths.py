"""The merge queue against real Git repositories: path lanes, lane inputs, documentation-only changes, pre-push hooks and the waits for a screen."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper import agent_results, cli, config as configuration, lane_coverage, merge_queue as mq
import host_isolation
from host_isolation import stretched

from test_support.queue import FLAGGED, Fixture, run
from test_support.queue_parts import BOTH_HERE, BUSY_CPU, CHECK

shard_by = "class"


class MainMoves(Fixture):
    def during_gate(self, name, content="x"):
        """Push name to main directly, as a session outside the queue does, while the lanes run."""
        real = mq.Worker.gate
        outside = self.base / "outside"
        run(self.base, "git", "clone", "-q", str(self.origin), str(outside))
        pushed = []
        def gate(worker, lanes, round_name, **options):
            outcome = real(worker, lanes, round_name, **options)
            if not pushed:
                pushed.append(True)
                path = outside / name
                path.parent.mkdir(exist_ok=True)
                path.write_text(content)
                run(outside, "git", "pull", "-q", "origin", "main")
                run(outside, "git", "add", name)
                run(outside, "git", "commit", "-qm", f"Outside {name}")
                run(outside, "git", "push", "-q", "origin", "HEAD:main")
            return outcome
        return patch.object(mq.Worker, "gate", gate)

    def test_a_record_on_main_carries_the_result_over(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.during_gate("records/one.json"): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        self.assertLessEqual({"a", "records"}, self.main_files())

    def test_a_code_read_markdown_input_on_main_gates_again(self):
        config = self.config()
        config["queue"]["unread"]["exclude"] = {"README.md": "the code gate reads this input"}
        self.publish(config)
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.during_gate("README.md", "changed input\n"): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 2)

    def test_unread_false_carries_nothing_over(self):
        config = self.config()
        config["queue"]["unread"] = False
        self.publish(config)
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.during_gate("README.md", "changed input\n"): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 2)

    def test_code_on_main_gates_again(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.during_gate("code"): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 2)

    def test_the_new_code_is_what_the_second_gate_reads(self):
        self.commit("right", "right")
        [identifier] = self.add("right")
        with self.during_gate("left"): self.work()
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertNotIn("right", self.main_files())

    def test_a_document_the_batch_also_changes_gates_again(self):
        self.commit("guide.md", "doc", "ours")
        [identifier] = self.add("doc")
        with self.during_gate("guide.md", "theirs"): self.work()
        self.assertEqual(self.state(identifier)["state"], "conflict")
        self.assertEqual(self.gates(), 1)


class PathLanes:
    """What a queue whose gate lanes are chosen by a batch's paths does whatever chooses them: the tests Inputs and
    MemberInputs share, each of which publishes its own lanes in setUp."""

    during_gate = MainMoves.during_gate

    def hook(self, body):
        PrePushHooks.hook(self, body)

    def runs(self):
        return PrePushHooks.runs(self)

    def app_gates(self):
        return len(self.app.read_text()) if self.app.exists() else 0

    def test_a_batch_runs_only_the_lanes_its_paths_select(self):
        self.commit("src/a.py", "a")
        [identifier] = self.add("a")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates(), self.app_gates()), (1, 0))
        self.commit("shared/b.py", "b")
        self.add("b")
        self.work()
        self.assertEqual((self.gates(), self.app_gates()), (2, 1))

    def test_main_moving_by_paths_of_other_lanes_carries_the_pass_over(self):
        self.commit("src/a.py", "a")
        [identifier] = self.add("a")
        with self.during_gate("app/view.py"): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates(), self.app_gates()), (1, 0))
        self.assertLessEqual({"src", "app"}, self.main_files())

    def gates_again_after(self, moved):
        self.commit("src/a.py", "a")
        [identifier] = self.add("a")
        with self.during_gate(moved): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 2)

    def test_main_moving_by_a_path_of_a_lane_the_batch_ran_gates_again(self):
        self.gates_again_after("src/b.py")

    def test_main_moving_by_a_path_of_both_lanes_gates_again(self):
        self.gates_again_after("shared/c.py")

    def test_a_lane_covers_the_pre_push_hook_only_when_its_paths_selected_it(self):
        config = self.config()
        config["queue"]["hookCoveredBy"] = {"app": "the hook's checks"}
        self.publish(config, "The app lane covers the hook")
        self.hook("exit 0")
        self.commit("app/view.py", "app")
        self.add("app")
        self.work()
        self.assertEqual(self.runs(), [])
        self.commit("src/a.py", "src")
        [identifier] = self.add("src")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(len(self.runs()), 1)

    def test_a_carry_by_path_reruns_the_preflight_lanes(self):
        self.preflight_check()
        self.commit("src/a.py", "a")
        [identifier] = self.add("a")
        with patch.object(mq.Worker, "carry_passes", return_value=False) as checked, \
                self.during_gate("app/view.py"):
            self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 2)
        self.assertEqual(checked.call_args_list[0].args[0][-1][-1], "preflight")


class Inputs(PathLanes, Fixture):
    """Lane inputs (vocaro/queuekeeper#289): a batch runs only the gate lanes whose inputs one of its paths matches,
    skips the gate when it matches none, and a pass carries over main moving by paths of other lanes or of none."""

    def setUp(self):
        Fixture.setUp(self)
        self.app = self.base / "app-gates"
        config = self.config()
        config["lanes"]["gate"]["inputs"] = ["src/**", "shared/*.py"]
        config["lanes"]["app"] = {"command": ["python3", "lane.py", str(self.app), str(self.base / "app-status")],
                                  "inputs": ["app/**", "shared/*.py"]}
        config["queue"]["lanes"] = ["gate", "app"]
        self.publish(config, "Select lanes by their inputs")
        self.ran = self.base / "hook-runs"

    def test_a_name_that_git_quotes_selects_the_lanes_its_folder_does(self):
        for name in ("src/café.py", 'src/q"uote.py', "src/back\\slash.py", "src/a\ttab.py"):
            with self.subTest(name=name):
                before = self.gates()
                self.commit(name, "odd")
                [identifier] = self.add("odd")
                self.work()
                self.assertEqual(self.state(identifier)["state"], "landed")
                self.assertEqual((self.gates() - before, self.app_gates()), (1, 0))

    def test_main_moving_a_file_out_of_a_lane_the_batch_ran_gates_again(self):
        worker = mq.Worker(mq.Queue(self.repo))
        self.commit("src/moved.py", "main-code", content="content\n" * 20)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        before = run(self.repo, "git", "rev-parse", "HEAD")
        (self.repo / "app").mkdir(exist_ok=True)
        run(self.repo, "git", "mv", "src/moved.py", "app/moved.py")
        run(self.repo, "git", "commit", "-qm", "Move it to the other lane")
        worker.checkout = self.repo
        self.assertEqual(set(worker.changed(before, run(self.repo, "git", "rev-parse", "HEAD"))),
                         {"src/moved.py", "app/moved.py"})

    def test_a_stack_whose_merge_edits_another_lanes_file_does_not_begin(self):
        tip = self.commit("app/one.py", "app-change")
        [identifier] = self.add("app-change")
        queue = mq.Queue(self.repo)
        [entry] = queue.waiting()
        worker = mq.Worker(queue)
        base = run(self.repo, "git", "rev-parse", mq.MAIN)
        paths = worker.own_paths(entry)
        config = self.config()
        for extra, begins in (("app/two.py", True), ("src/hidden.py", False)):
            with self.subTest(extra=extra):
                # As a merge commit's own edit is: on top of the base, but in no commit the entry names.
                self.commit(extra, "extra", start=tip)
                head = run(self.repo, "git", "rev-parse", "HEAD")
                runner = mq.Beside(worker, label="stacked", settles=False)
                def integrate(entries, base, **_):
                    runner.reset(head)
                    return entries
                stack = mq.Stack(worker, runner, [entry], base, ["app"], (), paths=paths, config=config)
                with patch.object(runner, "integrate", integrate), patch.object(runner, "gate", return_value=(0, None)) as gate:
                    self.assertEqual(stack.begin(), begins)
                    if begins:
                        stack.wait()
                        self.assertIn(extra, stack.paths)
                    self.assertEqual(gate.called, begins)
                if not begins: self.assertIsNotNone(stack.tip)  # so that the worker waits before it looks again

    def test_a_path_no_rule_covers_runs_every_lane(self):
        """With inputs, such a path runs no gate lane: the batch lands on the docs check, which is no gate."""
        self.commit("tools/make.txt", "x")
        [identifier] = self.add("x")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates(), self.app_gates()), (0, 0))
        self.assertIn("tools", self.main_files())

    def test_main_moving_by_a_path_no_rule_covers_gates_again(self):
        """With inputs, no lane reads such a path, so the pass stands."""
        self.commit("src/a.py", "a")
        [identifier] = self.add("a")
        with self.during_gate("tools/make.txt"): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates(), self.app_gates()), (1, 0))

    def test_a_change_to_the_lanes_own_settings_runs_every_lane(self):
        config = self.config()
        config["lanes"]["gate"]["inputs"] = ["src/**", "shared/*.py", "extra/**"]
        self.commit("queuekeeper.json", "settings", json.dumps(config))
        [identifier] = self.add("settings")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates(), self.app_gates()), (1, 1))

    def test_a_landing_records_the_gate_lanes_that_ran_as_a_partial_gate(self):
        self.commit("src/a.py", "a")
        [identifier] = self.add("a")
        self.work()
        entry = self.state(identifier)
        self.assertEqual(entry["partialGate"], {"lanes": ["gate"], "skipped": ["app"]})
        self.commit("shared/b.py", "b")
        [whole] = self.add("b")
        self.work()
        self.assertNotIn("partialGate", self.state(whole))

    def full_run_after(self, landings):
        config = self.config()
        config["queue"]["fullRun"] = {"landings": landings}
        self.publish(config, f"A full run on main after {landings}")

    def test_a_full_run_gates_main_whole_once_enough_partial_landings_are_owed_one(self):
        self.full_run_after(2)
        self.commit("src/a.py", "a")
        [first] = self.add("a")
        self.work()
        self.assertEqual((self.gates(), self.app_gates()), (1, 0))
        self.assertNotIn("fullRun", self.state(first))
        self.commit("app/b.py", "b")
        [second] = self.add("b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.work()
        # The second landing's own gate, then every lane on main.
        self.assertEqual((self.gates(), self.app_gates()), (2, 2), said.getvalue())
        self.assertIn("full run on main at", said.getvalue())
        head = run(self.repo, "git", "rev-parse", "origin/main")
        self.assertEqual([self.state(identifier)["fullRun"] for identifier in (first, second)], [head, head])
        self.assertEqual(mq.owed_full_run(self.repo, mq.Queue(self.repo).all()), [])
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_landing_gated_whole_since_covers_the_partial_ones_before_it(self):
        self.full_run_after(2)
        for name, path in (("a", "src/a.py"), ("b", "shared/b.py"), ("c", "app/c.py")):
            self.commit(path, name)
            self.add(name)
            self.work()
        # a is covered by b's whole gate, which ran on a main that holds it, and c alone is owed a full run.
        self.assertEqual([entry["subject"] for entry in mq.owed_full_run(self.repo, mq.Queue(self.repo).all())],
                         ["Add app/c.py"])
        self.assertEqual((self.gates(), self.app_gates()), (2, 2))

    def test_a_full_run_that_fails_holds_the_queue_and_names_the_first_landing_that_breaks_the_lane(self):
        """A path no lane's inputs name, which the lanes read all the same: the landing skips the gate, and only the
        full run finds it."""
        self.full_run_after(2)
        self.commit("tools/fine.txt", "fine")
        self.add("fine")
        self.work()
        self.commit("bad-input", "bad")
        [bad] = self.add("bad")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.work()
        self.assertEqual(self.state(bad)["state"], "landed")
        held = mq.Queue(self.repo).held()
        self.assertIn("the full run on main at", held, said.getvalue())
        self.assertIn(f"it first fails where {bad} landed", held)
        self.assertIn("no gate lane ran", held)
        # The whole gate, its rerun, the lane before the oldest of them, at the first and at the second.
        self.assertEqual(self.gates(), 5, said.getvalue())
        head = run(self.repo, "git", "rev-parse", "origin/main")
        self.assertEqual(self.state(bad)["fullRunFailed"], head)

    def failing_full_run(self, failures):
        """Land two partial gates, then work with the app lane failing in a run on main (a round named for main, or
        its rerun when failures is 2) as an intermittent failure does, though its lane passes."""
        self.full_run_after(2)
        self.commit("src/a.py", "a")
        [first] = self.add("a")
        self.work()
        self.commit("app/b.py", "b")
        [second] = self.add("b")
        original, rounds = mq.Worker.gate, []
        def gate(worker, lanes, name, **options):
            result = original(worker, lanes, name, **options)
            if name.endswith(("-main", "-main-rerun")):
                rounds.append(name)
                if len(rounds) <= failures:
                    worker.failed_lane = "app"
                    return 1, result[1]
            return result
        with contextlib.redirect_stdout(io.StringIO()) as said, patch.object(mq.Worker, "gate", gate):
            self.work()
        return first, second, rounds, said.getvalue()

    def test_a_lane_that_fails_a_full_run_and_passes_a_rerun_is_recorded_as_intermittent_without_a_search(self):
        first, second, rounds, said = self.failing_full_run(1)
        self.assertEqual([name.rsplit("-", 1)[-1] for name in rounds], ["main", "rerun"], said)
        self.assertIsNone(mq.Queue(self.repo).held(), said)
        head = run(self.repo, "git", "rev-parse", "origin/main")
        for identifier in (first, second):
            entry = self.state(identifier)
            self.assertEqual(entry["fullRun"], head)
            self.assertEqual(entry["fullRunIntermittent"]["lane"], "app")
            self.assertEqual(len(entry["fullRunIntermittent"]["logs"]), 2)
        self.assertIn("recorded as intermittent", said)
        self.assertIn("rerun of the same commit", said)
        self.assertEqual(mq.owed_full_run(self.repo, mq.Queue(self.repo).all()), [])
        [event] = mq.events.read(mq.Queue(self.repo).directory, kinds=["fullrun.intermittent"])
        self.assertEqual((event["lane"], len(event["logs"])), ("app", 2))
        self.assertIn("an intermittent failure", mq.describe(self.state(second)))

    def test_a_lane_that_fails_a_full_run_and_its_rerun_searches_the_landings_and_says_when_each_passes(self):
        first, second, rounds, said = self.failing_full_run(2)
        self.assertEqual([name.rsplit("-", 1)[-1] for name in rounds], ["main", "rerun"], said)
        held = mq.Queue(self.repo).held()
        self.assertIn("the failure looks intermittent: app", held, said)
        self.assertNotIn("fullRunIntermittent", self.state(second))
        head = run(self.repo, "git", "rev-parse", "origin/main")
        self.assertEqual(self.state(second)["fullRunFailed"], head)

    def test_a_lane_without_inputs_runs_for_every_change(self):
        config = self.config()
        del config["lanes"]["gate"]["inputs"]
        self.publish(config, "Only the app lane gives inputs")
        gates, apps = self.gates(), self.app_gates()
        self.commit("tools/make.txt", "x")
        [identifier] = self.add("x")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates() - gates, self.app_gates() - apps), (1, 0))


class MemberInputs(PathLanes, Fixture):
    """Inputs on the lanes of a gate lane group (vocaro/queuekeeper#289): a batch runs the group with only the lanes
    its paths select, skips the gate when it selects none, and runs them all for a path every lane reads."""

    def setUp(self):
        Fixture.setUp(self)
        self.app = self.base / "app-gates"
        config = self.config()
        config["lanes"]["unit"] = {**config["lanes"]["gate"], "inputs": ["src/**", "shared/*.py"]}
        config["lanes"]["app"] = {"command": ["python3", "lane.py", str(self.app), str(self.base / "app-status")],
                                  "inputs": ["app/**", "shared/*.py"]}
        config["lanes"]["gate"] = {"parallel": ["unit", "app"]}
        self.publish(config, "Gate on a group whose lanes give inputs")
        self.ran = self.base / "hook-runs"

    def landed(self, path, expected):
        self.commit(path, "a")
        [identifier] = self.add("a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.work()
        self.assertEqual(self.state(identifier)["state"], "landed", said.getvalue())
        self.assertEqual((self.gates(), self.app_gates()), expected, said.getvalue())
        return said.getvalue()

    def test_a_batch_runs_only_the_lanes_its_paths_select(self):
        said = self.landed("src/a.py", (1, 0))
        self.assertIn("gate: only unit of its lanes, which main's lane inputs select for the batch's paths", said)

    def test_disjoint_entries_already_waiting_gate_together_and_land_the_tested_heads_in_order(self):
        self.commit("src/a.py", "a")
        self.commit("app/b.py", "b")
        first, second = self.add("a", "b")
        original = mq.Worker.gate
        stacked_started = threading.Event()
        tested_heads = {}
        def gate(worker, lanes, name, **options):
            if worker.role == "batch":
                tested_heads[first] = worker.head()
                if not stacked_started.wait(stretched(20)):
                    raise AssertionError("the second gate did not start beside the first")
            elif worker.role == "stacked":
                tested_heads[second] = worker.head()
                stacked_started.set()
            return original(worker, lanes, name, **options)
        with (contextlib.redirect_stdout(io.StringIO()) as said,
              patch.object(mq.Worker, "gate", gate), patch.object(mq, "apart", BOTH_HERE),
              patch.object(mq, "STACK_POLL", 0.05),
              patch.object(mq.Worker, "stack_room", return_value=None),
              patch.object(mq.Worker, "admitted_mac", return_value=mq.HERE_MAC),
              patch.object(mq.farm, "destinations", return_value=("other-mac",))):
            self.assertEqual(self.work(), 0, said.getvalue())
        for identifier in [first, second]:
            entry = self.state(identifier)
            self.assertEqual((entry["state"], entry["landedAs"]), ("landed", tested_heads[identifier]))
        self.assertEqual(self.state(second)["gatedOn"], tested_heads[first])
        self.assertEqual((self.gates(), self.app_gates()), (1, 1), said.getvalue())
        self.assertIn("their paths and gate lanes are disjoint", said.getvalue())
        self.assertIn("gate: only app of its lanes", said.getvalue())

    def test_entries_with_different_paths_that_select_the_same_member_stay_in_one_batch(self):
        self.commit("src/a.py", "a")
        self.commit("src/b.py", "b")
        first, second = self.add("a", "b")
        queue = mq.Queue(self.repo)
        waiting = queue.waiting()
        with (patch.object(mq.farm, "destinations", return_value=("other-mac",)),
              patch.object(mq.Worker, "stack_room", return_value=None)):
            self.assertEqual(mq.Worker(queue).disjoint_batch(waiting, self.config()), (waiting, ()))
        self.assertEqual([entry["id"] for entry in waiting], [first, second])

    def test_a_disjoint_prefix_is_not_split_again_until_it_settles(self):
        self.commit("src/a.py", "a")
        self.commit("app/b.py", "b")
        first, second = self.add("a", "b")
        queue = mq.Queue(self.repo)
        waiting = queue.waiting()
        worker = mq.Worker(queue)
        with patch.object(mq.farm, "destinations", return_value=("other-mac",)):
            prefix, suffix = worker.disjoint_batch(waiting, self.config())
            self.assertEqual(([entry["id"] for entry in prefix], suffix), ([first], (second,)))
            self.assertEqual(worker.disjoint_batch(waiting, self.config()), (waiting, ()))

    def test_a_rename_counts_both_its_old_and_new_gate_lanes(self):
        self.commit("src/old.py", "source")
        self.commit("src/stays.py", "source-anchor", content="stays", start="source")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("src/a.py", "a")
        run(self.repo, "git", "checkout", "-q", "-B", "move", "origin/main")
        (self.repo / "app").mkdir()
        run(self.repo, "git", "mv", "src/old.py", "app/new.py")
        run(self.repo, "git", "commit", "-qm", "Move an input from the unit lane to the app lane")
        self.add("a", "move")
        queue = mq.Queue(self.repo)
        waiting = queue.waiting()
        with patch.object(mq.farm, "destinations", return_value=("other-mac",)):
            self.assertEqual(mq.Worker(queue).disjoint_batch(waiting, self.config()), (waiting, ()))

    def test_a_disjoint_pair_stays_in_one_batch_without_room_for_two_gates(self):
        self.commit("src/a.py", "a")
        self.commit("app/b.py", "b")
        self.add("a", "b")
        queue = mq.Queue(self.repo)
        waiting = queue.waiting()
        with (patch.object(mq.farm, "destinations", return_value=("other-mac",)),
              patch.object(mq.Worker, "stack_room", return_value="no capacity")):
            self.assertEqual(mq.Worker(queue).disjoint_batch(waiting, self.config()), (waiting, ()))

    def test_a_disjoint_stack_rechecks_inputs_against_the_integrated_tree(self):
        self.commit("app/temporary.py", "app-change")
        run(self.repo, "git", "mv", "app/temporary.py", "app/permanent.py")
        run(self.repo, "git", "commit", "-qm", "Rename the new input before it lands")
        [identifier] = self.add("app-change")
        queue = mq.Queue(self.repo)
        [entry] = queue.waiting()
        worker = mq.Worker(queue)
        runner = mq.Beside(worker, label="stacked", settles=False)
        base = run(self.repo, "git", "rev-parse", mq.MAIN)
        paths = worker.own_paths(entry)
        self.assertEqual(paths, {"app/temporary.py", "app/permanent.py"})

        stack = mq.Stack(worker, runner, [entry], base, ["gate"], (), paths=paths,
                         parallel_config=self.config())
        with patch.object(runner, "gate") as gate:
            self.assertFalse(stack.begin())
            self.assertIsNone(stack.thread)
            gate.assert_not_called()
        self.assertEqual(self.state(identifier)["state"], mq.QUEUED)

        self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], mq.LANDED)
        self.assertEqual((self.gates(), self.app_gates()), (0, 1))

    def test_a_path_of_both_lanes_runs_the_whole_group(self):
        self.assertNotIn("of its lanes", self.landed("shared/b.py", (1, 1)))

    def test_a_path_no_rule_covers_runs_every_lane(self):
        """With inputs on every lane of the group, such a path skips the gate."""
        self.landed("tools/make.txt", (0, 0))

    def test_a_lane_of_the_group_without_inputs_runs_for_every_change(self):
        config = self.config()
        del config["lanes"]["unit"]["inputs"]
        self.publish(config, "Only the app lane gives inputs")
        self.landed("tools/make.txt", (1, 0))

    def test_a_change_to_the_lanes_own_settings_runs_every_lane(self):
        config = self.config()
        config["lanes"]["unit"]["inputs"] = ["src/**", "shared/*.py", "extra/**"]
        self.commit("queuekeeper.json", "settings", json.dumps(config))
        [identifier] = self.add("settings")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates(), self.app_gates()), (1, 1))

    def test_main_moving_by_paths_of_other_lanes_carries_the_pass_over(self):
        """A move by a path of a lane of the group that the batch's paths did not choose carries the pass over."""
        self.commit("src/a.py", "a")
        [identifier] = self.add("a")
        with self.during_gate("app/view.py"): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates(), self.app_gates()), (1, 0))

    def test_a_landing_records_the_lanes_of_the_group_that_ran_as_a_partial_gate(self):
        self.commit("src/a.py", "a")
        [identifier] = self.add("a")
        self.work()
        entry = self.state(identifier)
        self.assertEqual(entry["partialGate"], {"lanes": ["gate"], "skipped": [],
                                                "members": {"gate": {"ran": ["unit"], "skipped": ["app"]}}})
        self.assertIn("partial gate: of gate's lanes, unit ran and app did not: no path it changes is among the "
                      "inputs of what did not run", mq.describe(entry))

    def test_main_moving_by_a_path_no_rule_covers_gates_again(self):
        """With inputs, no lane reads such a path, so the pass stands."""
        self.commit("src/a.py", "a")
        [identifier] = self.add("a")
        with self.during_gate("tools/make.txt"): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates(), self.app_gates()), (1, 0))

    def test_a_lane_covers_the_pre_push_hook_only_when_its_paths_selected_it(self):
        """A group covers the hook only when all of its lanes ran."""
        config = self.config()
        config["queue"]["hookCoveredBy"] = {"gate": "the hook's checks"}
        self.publish(config, "The gate covers the hook")
        self.hook("exit 0")
        self.landed("shared/b.py", (1, 1))
        self.assertEqual(self.runs(), [])
        self.commit("src/a.py", "src")
        [identifier] = self.add("src")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(len(self.runs()), 1)

    # A group is one gate lane, so no move by a path of its lanes carries over by lane.
    test_a_carry_by_path_reruns_the_preflight_lanes = None


class InputRules(unittest.TestCase):
    """Lane inputs read without a queue: the lanes each path selects, the parser's checks and qk doctor's report."""
    LANES = {"gate": {"command": ["true"], "inputs": ["src/**", "tests/**"]},
             "app": {"command": ["true"], "inputs": ["app/**", "*.xcconfig"]}, "provision": {"command": ["true"]}}

    def config(self, lanes=None, **queue):
        return {"lanes": lanes or self.LANES, "queue": {"lanes": ["gate", "app"], **queue}}

    def parsed(self, lanes, named=("gate", "app"), **queue):
        return configuration.parse(json.dumps({"schemaVersion": 1, "name": "demo", "lanes": lanes,
                                               "queue": {"lanes": list(named), **queue}}))

    def test_each_path_selects_the_lanes_whose_inputs_match_it(self):
        config = self.config()
        cases = [("src/a/b.py", {"gate"}), ("app/x.swift", {"app"}), ("Base.xcconfig", {"app"}),
                 ("Makefile", set()), ("sub/Base.xcconfig", set()), ("doc/a.md", set()),
                 ("queuekeeper.json", None), ("queuekeeper-workspace.json", None)]
        for path, expected in cases:
            with self.subTest(path=path):
                self.assertEqual(configuration.affected_by(config, path), expected)
        self.assertEqual(configuration.affected_lanes(config, ["src/a.py", "Makefile"]), ["gate"])
        self.assertEqual(mq.lanes_of(config, ["app/x.swift"]), ["app"])

    def test_a_batch_of_paths_no_lane_names_skips_the_gate_as_unread_paths_do(self):
        config = self.config()
        self.assertEqual(mq.docs_lanes(config, ["Makefile", "assets/a.png"]), ["docs"])
        self.assertIsNone(mq.docs_lanes(config, ["Makefile", "src/a.py"]))
        self.assertIsNone(mq.docs_lanes(config, ["Makefile", "queuekeeper.json"]))
        self.assertTrue(mq.carried_over("Makefile", config, set()))
        self.assertFalse(mq.carried_over("src/a.py", config, set()))
        self.assertFalse(mq.carried_by_rules("app/x.swift", config, set(), ["gate"]))
        without_provision = self.config({name: lane for name, lane in self.LANES.items() if name != "provision"})
        self.assertTrue(mq.carried_by_rules("app/x.swift", without_provision, set(), ["gate"]))
        self.assertFalse(mq.carried_by_rules("queuekeeper.json", config, set(), ["gate"]))

    def test_a_lane_without_inputs_runs_for_every_change_and_nothing_skips_the_gate(self):
        config = self.config({**self.LANES, "app": {"command": ["true"]}})
        self.assertEqual(configuration.affected_by(config, "Makefile"), {"app"})
        self.assertEqual(configuration.affected_by(config, "src/a.py"), {"gate", "app"})
        self.assertIsNone(mq.docs_lanes(config, ["Makefile"]))
        self.assertEqual(mq.docs_lanes(config, ["README.md"]), ["docs"])

    def test_what_queue_unread_says_code_reads_runs_every_lane(self):
        """A path queue.unread excludes, or any path where it is false, is one code reads: with no lane's inputs
        naming it, every gate lane runs, since nothing says which."""
        excluded = self.config(unread={"exclude": {"assets/": "a test reads them"}})
        self.assertIsNone(configuration.affected_by(excluded, "assets/a.png"))
        self.assertIsNone(mq.docs_lanes(excluded, ["assets/a.png"]))
        self.assertEqual(configuration.affected_by(excluded, "Makefile"), set())
        never = self.config(unread=False)
        self.assertIsNone(configuration.affected_by(never, "Makefile"))
        self.assertIsNone(mq.docs_lanes(never, ["Makefile"]))
        self.assertEqual(configuration.affected_by(never, "src/a.py"), {"gate"})

    def test_the_parser_takes_inputs_of_gate_lanes_only_and_not_beside_queue_affected(self):
        self.parsed(self.LANES)
        self.parsed({"gate": {"parallel": ["app"], "inputs": ["src/**"]}, "app": {"command": ["true"]}},
                    named=["gate"])
        for inputs in ([], "src/**", ["src/**", "src/**"], [""], ["/src/**"], [1]):
            with self.subTest(inputs=inputs), self.assertRaisesRegex(ValueError, "gate.inputs"):
                self.parsed({**self.LANES, "gate": {"command": ["true"], "inputs": inputs}})
        with self.assertRaisesRegex(ValueError, "provision.inputs is given for a lane that is not one of the gate"):
            self.parsed({**self.LANES, "provision": {"command": ["true"], "inputs": ["src/**"]}})

    def test_queue_affected_is_refused_with_the_inputs_that_read_the_same(self):
        """vocaro/queuekeeper#289 retired it: no project's main gave it, and lane inputs say the same from the lanes."""
        plain = {"gate": {"command": ["true"]}, "app": {"command": ["true"]}}
        rules = [{"paths": ["src/**"], "lanes": ["gate"]}, {"paths": ["app/**", "shared/*.py"], "lanes": ["app"]},
                 {"paths": ["shared/*.py"], "lanes": ["gate", "app"]}]
        with self.assertRaises(ValueError) as refused: self.parsed(plain, affected=rules)
        said = str(refused.exception)
        self.assertIn("queue.affected, which each gate lane's inputs replaced (vocaro/queuekeeper#289)", said)
        self.assertIn('"gate": ["src/**", "shared/*.py"]', said)
        self.assertIn('"app": ["app/**", "shared/*.py"]', said)
        self.assertIn("runs no gate lane, where under queue.affected it ran every one", said)
        with self.assertRaisesRegex(ValueError, "queue.affected, which each gate lane's inputs replaced"):
            self.parsed(plain, affected="x")
        self.assertNotIn("affected", mq.MAIN_ONLY)

    GROUP = {"gate": {"parallel": ["unit", "app"]}, "unit": {"command": ["true"], "inputs": ["src/**", "shared/*.py"]},
             "app": {"command": ["true"], "inputs": ["app/**", "shared/*.py"]}}

    def group(self, lanes=None, **queue):
        return {"lanes": lanes or self.GROUP, "queue": {"lanes": ["gate"], **queue}}

    def test_a_groups_lanes_give_inputs_and_a_batch_selects_among_them(self):
        config = self.group()
        self.assertEqual(configuration.lane_inputs(config), {"gate": ["src/**", "shared/*.py", "app/**"]})
        cases = [(["src/a.py"], ["unit"]), (["app/x.swift", "Makefile"], ["app"]), (["shared/a.py"], None),
                 (["src/a.py", "app/b.swift"], None), (["src/a.py", "queuekeeper.json"], None), ([], None),
                 (["src/a.py", "README.md"], ["unit"])]
        for changed, expected in cases:
            with self.subTest(changed=changed):
                self.assertEqual(configuration.selected_members(config, "gate", changed), expected)
        self.assertEqual(mq.group_members(config, ["gate"], ["src/a.py"]), {"gate": ["unit"]})
        self.assertEqual(mq.group_members(config, ["gate"], ["shared/a.py"]), {})
        self.assertEqual(mq.docs_lanes(config, ["Makefile"]), ["docs"])
        # A path queue.unread says code reads, which no lane names, runs them all.
        excluded = self.group(unread={"exclude": {"assets/": "a test reads them"}})
        self.assertIsNone(configuration.selected_members(excluded, "gate", ["src/a.py", "assets/a.png"]))

    def test_a_lane_of_a_group_without_inputs_runs_whenever_the_group_does_and_for_every_change(self):
        config = self.group({**self.GROUP, "unit": {"command": ["true"]}})
        self.assertEqual(configuration.lane_inputs(config), {})
        self.assertIsNone(mq.docs_lanes(config, ["Makefile"]))
        self.assertEqual(configuration.selected_members(config, "gate", ["Makefile"]), ["unit"])
        self.assertIsNone(configuration.selected_members(config, "gate", ["app/a.swift"]))
        # A group that gives its own runs whole or not at all.
        whole = self.group({"gate": {"parallel": ["unit"], "inputs": ["src/**"]}, "unit": {"command": ["true"]}})
        self.assertIsNone(configuration.selected_members(whole, "gate", ["src/a.py"]))

    def test_the_parser_takes_inputs_of_a_gate_groups_lanes_and_not_of_both(self):
        self.parsed(self.GROUP, named=["gate"])
        with self.assertRaisesRegex(ValueError, "gate.inputs and unit.inputs are both given"):
            self.parsed({**self.GROUP, "gate": {"parallel": ["unit", "app"], "inputs": ["src/**"]}}, named=["gate"])
        with self.assertRaisesRegex(ValueError, "unit.inputs is given for a lane that is not one of the gate lanes"):
            self.parsed({**self.GROUP, "other": {"command": ["true"]}}, named=["other"])

    def test_a_partial_gate_names_what_ran_and_carry_over_reads_a_groups_chosen_lanes(self):
        config = self.group()
        self.assertIsNone(mq.partial_gate(config, ["shared/a.py"]))
        partial = mq.partial_gate(config, ["src/a.py"])
        self.assertEqual(partial, {"lanes": ["gate"], "skipped": [],
                                   "members": {"gate": {"ran": ["unit"], "skipped": ["app"]}}})
        self.assertEqual(mq.partial_gate(self.config(), ["app/x.swift"]), {"lanes": ["app"], "skipped": ["gate"]})
        self.assertEqual(mq.partial_said(mq.partial_gate(self.config(), ["app/x.swift"])),
                         "of the gate lanes, the app lane ran and the gate lane did not: no path it changes is among "
                         "the inputs of what did not run")
        members = mq.group_members(config, ["gate"], ["src/a.py"])
        # main moving by a path of the lane left out carries; by one of the lane that ran, or of both, does not.
        self.assertTrue(mq.carried_by_rules("app/x.swift", config, set(), ["gate"], members))
        self.assertFalse(mq.carried_by_rules("src/b.py", config, set(), ["gate"], members))
        self.assertFalse(mq.carried_by_rules("shared/b.py", config, set(), ["gate"], members))
        self.assertFalse(mq.carried_by_rules("app/x.swift", config, set(), ["gate"]))
        self.assertFalse(mq.carried_by_rules("queuekeeper.json", config, set(), ["gate"], members))
        # A lane of the group that gives no inputs reads every path.
        loose = self.group({**self.GROUP, "unit": {"command": ["true"]}})
        self.assertFalse(mq.carried_by_rules("app/x.swift", loose, set(), ["gate"], {"gate": ["unit"]}))

    def test_queue_full_run_is_false_or_positive_counts_and_only_mains(self):
        self.assertEqual(configuration.full_run(self.config()), {"landings": 5, "minutes": 240})
        self.assertEqual(configuration.full_run(self.config(fullRun={"minutes": 30})), {"landings": 5, "minutes": 30})
        self.assertIsNone(configuration.full_run(self.config(fullRun=False)))
        self.parsed(self.LANES, fullRun=False)
        self.parsed(self.LANES, fullRun={"landings": 1, "minutes": 1})
        for refused in (True, {}, {"landings": 0}, {"minutes": 1.5}, {"hours": 1}, 5):
            with self.subTest(refused=refused), self.assertRaisesRegex(ValueError, "queue.fullRun"):
                self.parsed(self.LANES, fullRun=refused)
        self.assertIn("fullRun", mq.MAIN_ONLY)

    def test_only_main_may_give_inputs(self):
        own = mq.as_batch(json.loads(json.dumps(self.config())))
        self.assertEqual(configuration.lane_inputs(own), {})
        self.assertIsNone(mq.docs_lanes(own, ["Makefile"]))

    def test_rides_says_what_skips_the_gate_and_which_lanes_run(self):
        self.assertEqual(mq.rides(self.config(), {"app/x.swift"}),
                         "rides the code gate: app/x.swift is a path a gate lane reads; of the gate lanes, only the "
                         "app lane, which main's lane inputs select for its paths")
        self.assertEqual(mq.rides(self.config(), {"Makefile"}),
                         "skips the code gate: no gate lane's inputs name Makefile nor any other path it changes; it "
                         "lands on the docs lane")
        self.assertIn("is documentation only", mq.rides(self.config(), {"README.md"}))

    def test_doctor_lists_the_files_that_skip_the_gate_and_globs_that_match_nothing(self):
        tracked = ["src/a.py", "app/b.swift", "README.md", "Makefile", "tools/x.py", "queuekeeper.json"]
        found = lane_coverage.affected_paths(Path("."), self.config(), tracked)
        self.assertEqual(found, {"skipping": ["Makefile", "tools/x.py"],
                                 "unmatched": ["gate: tests/**", "app: *.xcconfig"], "problems": []})
        [note] = lane_coverage.skipping_notes(found)
        self.assertIn("Makefile, tools/x.py", note)
        [warning] = lane_coverage.affected_warnings(found)
        self.assertIn("gate: tests/**, app: *.xcconfig", warning)
        self.assertIsNone(lane_coverage.affected_paths(Path("."), {"lanes": {}, "queue": {}}, tracked))
        grouped = lane_coverage.affected_paths(Path("."), self.group(), tracked)
        self.assertEqual((grouped["skipping"], grouped["unmatched"]),
                         (["Makefile", "tools/x.py"], ["gate: shared/*.py"]))


class PrePushHooks(Fixture):
    def setUp(self):
        super().setUp()
        self.ran = self.base / "hook-runs"

    def hook(self, body, directory=None):
        """A pre-push hook that records each run's arguments and stdin, then runs body."""
        path = (directory or self.repo / ".git/hooks") / "pre-push"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'#!/bin/sh\nread -r told\necho "$1 $2 $told" >> "{self.ran}"\n{body}\n')
        host_isolation.executable(path)

    def runs(self):
        return self.ran.read_text().splitlines() if self.ran.exists() else []

    def opt_in(self, covering, branch=None):
        """Name covering in queuekeeper.json, directly on main or on a branch of its own."""
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["queue"]["hookCoveredBy"] = covering
        run(self.repo, "git", "fetch", "-q", "origin")
        run(self.repo, "git", "checkout", "-q", "-B", branch or "opt-in", "origin/main")
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "Opt in")
        if not branch: run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def test_a_passing_hook_lands_and_was_told_what_git_tells_it(self):
        tip = self.commit("a", "a")
        before = run(self.repo, "git", "rev-parse", "origin/main")
        [identifier] = self.add("a")
        self.hook("exit 0")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        landed = self.state(identifier)["landedAs"]
        self.assertEqual(run(self.repo, "git", "log", "-1", "--format=%T", landed),
                         run(self.repo, "git", "log", "-1", "--format=%T", tip))
        self.assertEqual(self.runs(), [f"origin {self.origin} HEAD {landed} refs/heads/main {before}"])

    def test_no_hook_lands(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")

    def test_a_hook_tracked_under_a_relative_hooks_path_runs_from_the_tested_commit(self):
        self.hook(f'grep -q marker hooks/pre-push && touch "{self.base}/saw-tree"', self.repo / "hooks")
        with (self.repo / "hooks/pre-push").open("a") as file: file.write("# marker\n")
        run(self.repo, "git", "add", "hooks")
        run(self.repo, "git", "commit", "-qm", "Track the hook")
        run(self.repo, "git", "push", "-q", "--no-verify", "origin", "HEAD:main")
        run(self.repo, "git", "config", "core.hooksPath", "hooks")
        self.commit("a", "a")
        [identifier] = self.add("a")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(len(self.runs()), 1)
        self.assertTrue((self.base / "saw-tree").exists())

    def test_the_batchs_own_hook_does_not_run_here_when_its_lanes_require_isolation(self):
        self.hook("exit 1", self.repo / "hooks")
        run(self.repo, "git", "add", "hooks")
        run(self.repo, "git", "commit", "-qm", "Track the hook")
        run(self.repo, "git", "push", "-q", "--no-verify", "origin", "HEAD:main")
        run(self.repo, "git", "fetch", "-q", "origin")
        worker = mq.Worker(mq.Queue(self.repo))
        worker.prepare()
        run(self.repo, "git", "config", "core.hooksPath", "hooks")
        head = run(self.repo, "git", "rev-parse", "origin/main")
        worker.reset(head)
        status, log = worker.pre_push(head, isolated=True)
        self.assertEqual((status, self.runs()), (0, []))
        self.assertIn("hooks/pre-push is part of the commit", log.read_text())
        self.assertEqual(worker.pre_push(head)[0], 1)
        self.assertEqual(len(self.runs()), 1)
        # A link that the commit holds is its own hook, wherever it leads.
        self.hook("exit 1", self.repo.parent / "outside")
        own = worker.checkout / "hooks/pre-push"
        own.unlink()
        own.symlink_to(self.repo.parent / "outside/pre-push")
        self.assertEqual(worker.pre_push(head, isolated=True)[0], 0)
        self.assertEqual(worker.pre_push(head)[0], 1)
        # So is a hook that Git's settings define, which Git before 2.54 does not run at all.
        run(self.repo, "git", "config", "hook.own.event", "pre-push")
        run(self.repo, "git", "config", "hook.own.command", "exit 1")
        self.assertEqual(worker.configured_hooks(), ["-c", "hook.own.enabled=false"])
        run(self.repo, "git", "config", "core.hooksPath", "/dev/null")
        self.assertEqual(worker.pre_push(head, isolated=True)[0], 0)
        run(self.repo, "git", "config", "--remove-section", "hook.own")
        # The owner's own hook, outside the batch, runs as before.
        run(self.repo, "git", "config", "--unset", "core.hooksPath")
        self.hook("exit 0")
        before = len(self.runs())
        self.assertEqual(worker.pre_push(head, isolated=True)[0], 0)
        self.assertEqual(len(self.runs()), before + 1)

    def test_the_hook_runs_before_any_connection(self):
        """The drop on 2026-10-31 came from a connection held open through the hook's wait."""
        order = self.base / "order"
        wrapper = self.base / "receive-pack"
        wrapper.write_text(f'#!/bin/sh\necho connect >> "{order}"\nexec git-receive-pack "$@"\n')
        host_isolation.executable(wrapper)
        run(self.repo, "git", "config", "remote.origin.receivepack", str(wrapper))
        self.hook(f'echo hook >> "{order}"')
        self.commit("a", "a")
        [identifier] = self.add("a")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(order.read_text().split(), ["hook", "connect"])

    def test_a_hook_refusal_sends_back_after_one_run_and_names_its_log(self):
        self.hook("echo the reason >&2\nexit 1")
        self.commit("a", "a")
        [identifier] = self.add("a")
        self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertNotIn("a", self.main_files())
        self.assertEqual(len(self.runs()), 1)
        entry = self.state(identifier)
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertIn("refused", entry["why"])
        self.assertIn("the reason", Path(entry["log"]).read_text())
        result = agent_results.entry_result(mq.Queue(self.repo), entry)
        self.assertEqual(result["failure"]["category"], "publication-refused")
        self.assertEqual(result["recovery"]["reasonCode"], "publication-refused")

    def test_no_verdict_from_the_hook_tries_it_again_without_another_gate(self):
        for status in (3, 75, 78):
            with self.subTest(status=status):
                self.ran.unlink(missing_ok=True)
                self.hook(f'[ "$(wc -l < "{self.ran}")" -gt 1 ] && exit 0\nexit {status}')
                gates = self.gates()
                self.commit(f"a{status}", f"a{status}")
                [identifier] = self.add(f"a{status}")
                self.assertEqual(self.work(), 0)
                self.assertEqual(self.state(identifier)["state"], "landed")
                self.assertEqual(len(self.runs()), 2)
                self.assertEqual(self.gates(), gates + 1)

    def test_no_verdict_from_the_hook_waits_for_the_host_before_it_runs_again(self):
        self.hook(f'[ "$(wc -l < "{self.ran}")" -gt 1 ] && exit 0\nexit 3')
        self.commit("a", "a")
        [identifier] = self.add("a")
        busy = ("memory", "memory pressure is level 2 (warning), not 1 (normal)")
        with self.host([busy, None]) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(slept, [mq.SETTLE_POLL])
        self.assertEqual(len(self.runs()), 2)
        self.assertIn("memory pressure is level 2 (warning), not 1 (normal): the pre-push hook runs again once the host "
                      "settles", said.getvalue())

    def test_a_hook_that_gave_no_verdict_comes_back_when_the_host_stays_busy(self):
        self.hook("exit 3")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.host([BUSY_CPU]) as (slept, _):
            self.assertEqual(self.work(), 0)
        self.assertEqual(sum(slept), mq.SETTLE_LIMIT)
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertIsNone(mq.Queue(self.repo).held())
        why = self.state(identifier)["why"]
        self.assertIn("the pre-push hook gave no verdict, exit 3, on", why)
        self.assertIn(f"the host did not settle in {mq.SETTLE_LIMIT}s", why)

    def test_a_hook_that_keeps_giving_no_verdict_comes_back_without_a_test_failure(self):
        self.hook("exit 75")
        self.commit("a", "a")
        [identifier] = self.add("a")
        self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertEqual(len(self.runs()), 2)
        self.assertEqual(self.gates(), 1)
        self.assertIn("no verdict, exit 75", self.state(identifier)["why"])
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_dropped_connection_does_not_run_the_hook_again(self):
        self.hook("exit 0")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.remote_says("fatal: the remote end hung up unexpectedly", {1}, "push"): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(len(self.runs()), 1)

    def test_a_carried_over_commit_is_a_new_commit_and_runs_the_hook_again(self):
        outside = self.base / "outside"
        run(self.base, "git", "clone", "-q", str(self.origin), str(outside))
        (outside / "records").mkdir()
        (outside / "records/one.json").write_text("{}")
        run(outside, "git", "add", "records")
        run(outside, "git", "commit", "-qm", "A record")
        self.hook(f'[ "$(wc -l < "{self.ran}")" -gt 1 ] && exit 0\n'
                  f'unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE\ngit -C "{outside}" push -q origin HEAD:main\nexit 0')
        self.commit("a", "a")
        [identifier] = self.add("a")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        first, second = [line.split()[3] for line in self.runs()]
        self.assertNotEqual(first, second)
        self.assertEqual(second, self.state(identifier)["landedAs"])
        self.assertLessEqual({"a", "records"}, self.main_files())

    def test_main_opting_in_replaces_the_hook_and_says_so(self):
        self.opt_in({"gate": "all the hook runs"})
        self.hook("exit 1")
        self.commit("a", "a")
        [identifier] = self.add("a")
        said = []
        with patch.object(mq.Worker, "say", lambda worker, words: said.append(words)): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.runs(), [])
        self.assertTrue(any("hookCoveredBy says gate" in words for words in said), said)

    def test_a_covering_lane_that_fails_still_stops_the_commit(self):
        self.opt_in({"gate": "all the hook runs"})
        self.hook("exit 0")
        self.commit("bad", "bad")
        [identifier] = self.add("bad")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertNotIn("bad", self.main_files())

    def test_a_branch_cannot_opt_itself_out_of_the_hook(self):
        self.opt_in({"gate": "all the hook runs"}, branch="sneaks")
        self.hook("exit 1")
        [identifier] = self.add("sneaks")
        self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertEqual(len(self.runs()), 1)

    def test_the_commit_that_first_names_the_lanes_cannot_opt_out_either(self):
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["checks"] = config["lanes"].pop("gate")
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "No gate lane yet")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        run(self.repo, "git", "checkout", "-q", "-B", "name", "origin/main")
        config["queue"].update(lanes=["checks"], hookCoveredBy={"checks": "all the hook runs"})
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "Name the lanes")
        self.hook("exit 1")
        [identifier] = self.add("name")
        self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertEqual(len(self.runs()), 1)

    def test_the_opt_in_must_name_lanes_the_queue_runs_and_what_they_cover(self):
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["other"] = {"command": ["true"]}
        for bad in ({"other": "not a queue lane"}, {"absent": "no such lane"}, {"gate": ""}, {"gate": "  "}, {"gate": 1},
                    {}, ["gate"], "gate"):
            with self.subTest(bad=bad):
                (self.repo / "queuekeeper.json").write_text(json.dumps({**config, "queue": {"hookCoveredBy": bad}}))
                with self.assertRaisesRegex(ValueError, "hookCoveredBy"): self.config()
        for queue in ({"hookCoveredBy": {"gate": "the default lane"}},
                      {"lanes": ["other"], "hookCoveredBy": {"other": "a named lane"}}):
            (self.repo / "queuekeeper.json").write_text(json.dumps({**config, "queue": queue}))
            self.assertEqual(self.config()["queue"], queue)
        # A named list replaces the default gate lane.
        (self.repo / "queuekeeper.json").write_text(json.dumps(
            {**config, "queue": {"lanes": ["other"], "hookCoveredBy": {"gate": "not run"}}}))
        with self.assertRaisesRegex(ValueError, "hookCoveredBy"): self.config()


class CarryOverChecks(Fixture):
    during_gate = MainMoves.during_gate

    def setUp(self):
        super().setUp()
        self.seen = self.base / "seen"
        (self.repo / "check.py").write_text(CHECK)
        run(self.repo, "git", "add", "check.py")
        run(self.repo, "git", "commit", "-qm", "Add a check")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def name_checks(self, *checks):
        """Put queue.carryOverChecks on main, as a project does, and return that commit."""
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["queue"]["carryOverChecks"] = list(checks)
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "Name the carry-over checks")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        return run(self.repo, "git", "rev-parse", "HEAD")

    def check(self, fails_on="absent", base="origin/main", **more):
        return {"command": ["python3", "check.py", fails_on, str(self.seen), base], **more}

    def runs(self):
        return self.seen.read_text().splitlines() if self.seen.exists() else []

    def test_a_passing_check_carries_on_the_rebased_tree(self):
        self.name_checks(self.check(base="{base}"))
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.during_gate("records/one.json"): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        # {base} reached the check, which then saw main's move and the batch together.
        self.assertEqual(self.runs(), ["a records/one.json"])

    def test_a_check_against_origin_main_does_not_see_the_move(self):
        """Why {base} exists: origin/main is already the new main when a check runs."""
        self.name_checks(self.check())
        self.commit("a", "a")
        self.add("a")
        with self.during_gate("records/one.json"): self.work()
        self.assertEqual(self.runs(), ["a"])

    def test_a_failing_check_gates_again_with_no_blame(self):
        self.name_checks(self.check(fails_on="records/one.json"))
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.during_gate("records/one.json"), patch("builtins.print") as said: self.work()
        self.assertEqual(self.gates(), 2)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertNotIn("why", self.state(identifier))
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertIn("gating again", " ".join(str(call) for call in said.call_args_list))

    def test_checks_stop_at_the_first_failure(self):
        self.name_checks(self.check(fails_on="records/one.json"), self.check())
        self.commit("a", "a")
        self.add("a")
        with self.during_gate("records/one.json"): self.work()
        self.assertEqual(len(self.runs()), 1)

    def test_a_check_is_not_run_without_a_carry_over(self):
        self.name_checks(self.check())
        self.commit("a", "a")
        self.add("a")
        self.work()
        self.assertEqual(self.runs(), [])
        self.commit("b", "b")
        self.add("b")
        with self.during_gate("code"): self.work()
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.gates(), 3)

    def test_paths_limit_a_check_to_moves_of_them(self):
        self.name_checks(self.check(paths=["records/"]))
        self.commit("a", "a")
        self.add("a")
        with self.during_gate("doc/other.md"): self.work()
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.gates(), 1)

    def test_paths_name_a_directory(self):
        self.name_checks(self.check(paths=["records/"]))
        self.commit("a", "a")
        self.add("a")
        with self.during_gate("records/one.json"): self.work()
        self.assertEqual(len(self.runs()), 1)

    def test_paths_name_a_file(self):
        self.name_checks(self.check(paths=["doc/guide.md"]))
        self.commit("a", "a")
        self.add("a")
        with self.during_gate("doc/guide.md"): self.work()
        self.assertEqual(len(self.runs()), 1)

    def test_a_check_that_cannot_start_gates_again(self):
        self.name_checks({"command": ["/nonexistent/check"]})
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.during_gate("records/one.json"): self.work()
        self.assertEqual(self.gates(), 2)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_check_past_its_limit_gates_again(self):
        self.name_checks({"command": ["python3", "hangs.py"]})
        self.commit("a", "a")
        [identifier] = self.add("a")
        real = mq.processes.run
        def bounded(command, **options):
            if "hangs.py" in command: raise mq.processes.TimedOut("past its limit")
            return real(command, **options)
        with self.during_gate("records/one.json"), patch.object(mq.processes, "run", bounded): self.work()
        self.assertEqual(self.gates(), 2)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_document_that_fails_the_docs_check_gates_again(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.during_gate("README.md", "[gone](missing.md)\n"): self.work()
        self.assertEqual(self.gates(), 2)
        self.assertEqual(self.state(identifier)["state"], "landed")

    def test_a_document_that_passes_the_docs_check_carries(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.during_gate("README.md", "fine\n"): self.work()
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.state(identifier)["state"], "landed")

    def test_the_configuration_is_checked(self):
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        good = {"command": ["python3", "x.py"]}
        for checks in ([], [good], [{**good, "paths": ["records/", "guide.md"]}]):
            (self.repo / "queuekeeper.json").write_text(json.dumps({**config, "queue": {"carryOverChecks": checks}}))
            self.assertEqual(self.config()["queue"]["carryOverChecks"], checks)
        for bad in ("python3 x.py", {"command": ["x"]}, ["python3 x.py"], [["python3", "x.py"]], [{}], [{"command": []}],
                    [{"command": "python3 x.py"}], [{"command": ["python3", ""]}], [{"command": ["x"], "other": 1}],
                    [{"command": ["x"], "paths": []}], [{"command": ["x"], "paths": "records/"}],
                    [{"command": ["x"], "paths": [""]}]):
            with self.subTest(bad=bad):
                (self.repo / "queuekeeper.json").write_text(json.dumps({**config, "queue": {"carryOverChecks": bad}}))
                with self.assertRaisesRegex(ValueError, "carryOverChecks"): self.config()

    def test_the_schema_knows_the_setting(self):
        schema = json.loads((ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        check = schema["properties"]["queue"]["properties"]["carryOverChecks"]["items"]
        self.assertEqual(set(check["properties"]), {"command", "paths"})


class DocsOnly(Fixture):
    def setUp(self):
        super().setUp()
        self.docs_counter, self.docs_status = self.base / "docs-runs", self.base / "docs-status"
        self.ran = self.base / "hook-runs"
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["docs"] = {"command": ["python3", "lane.py", str(self.docs_counter), str(self.docs_status)]}
        paths = {**config["queue"]["unread"]["paths"], "doc/": "no code lane reads it", "README.md": "nor this"}
        self.configured = config
        self.publish({**config, "queue": {**config["queue"], "unread": {"paths": paths, "defaults": False}}},
                     "Declare the docs")

    def docs_runs(self):
        return len(self.docs_counter.read_text()) if self.docs_counter.exists() else 0

    def test_a_docs_only_batch_runs_only_the_docs_lanes_and_lands_as_one(self):
        self.commit("doc/guide.md", "guide"); self.commit("README.md", "readme"); self.commit("doc/papers.tsv", "tsv")
        ids = self.add("guide", "readme", "tsv")
        said = []
        with patch.object(mq.Worker, "say", lambda worker, words: said.append(words)): self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed"] * 3)
        self.assertEqual((self.gates(), self.docs_runs()), (0, 1))
        self.assertEqual([self.state(i)["docsOnly"] for i in ids], [["docs"]] * 3)
        self.assertLessEqual({"doc", "README.md"}, self.main_files())
        self.assertTrue(any("by main's queue.unread: running only docs" in words for words in said), said)
        self.assertIn("docs lanes only (docs): no gate of that commit", mq.describe(self.state(ids[0])))

    def test_a_docs_only_batch_runs_the_lanes_its_paths_name_and_records_why(self):
        """vocaro/queuekeeper#27: a path that one small check reads names that check's lane, and a docs-only batch
        that changes it runs that lane beside the docs lanes, never the gate, and its landing says so."""
        privacy = self.base / "privacy-runs"
        config = json.loads(json.dumps(self.configured))
        config["lanes"]["privacy"] = {"command": ["python3", "lane.py", str(privacy), str(self.base / "privacy-status")]}
        why = "only the privacy check reads it"
        unread = {"paths": {**config["queue"]["unread"]["paths"], "doc/release/": {"why": why, "lanes": ["privacy"]}}}
        self.publish({**config, "queue": {**config["queue"], "unread": unread}}, "Name the privacy lane")
        (self.repo / "doc/release").mkdir(parents=True, exist_ok=True)
        self.commit("doc/release/notes.md", "notes")
        [notes] = self.add("notes")
        said = []
        with patch.object(mq.Worker, "say", lambda worker, words: said.append(words)): self.assertEqual(self.work(), 0)
        state = self.state(notes)
        self.assertEqual((state["state"], self.gates(), len(privacy.read_text())), ("landed", 0, 1))
        self.assertEqual(state["docsOnly"], ["docs", "privacy"])
        self.assertEqual(state["docsNamed"], {"privacy": {"doc/release/": why}})
        named = f"privacy for doc/release/ ({why})"
        self.assertIn(f"queue.unread.paths named {named}", mq.describe(state))
        self.assertTrue(any(f"queue.unread.paths names {named}" in words for words in said), said)

    def landed_order(self, *ids):
        """The entries' landed commits, oldest on main first."""
        run(self.repo, "git", "fetch", "-q", "origin")
        history = run(self.repo, "git", "rev-list", "--reverse", "origin/main").split()
        return sorted(ids, key=lambda identifier: history.index(self.state(identifier)["landedAs"]))

    def test_a_docs_only_entry_queued_with_code_never_rides_the_code_gate(self):
        """historical issue 394: queued behind and beside code entries, a docs-only entry lands first, on the docs
        lanes alone, and the code entries gate without it. The old worker gated all three together, every lane."""
        self.commit("code", "code"); self.commit("doc/guide.md", "guide"); self.commit("more", "more")
        code, guide, more = self.add("code", "guide", "more")
        said = []
        with patch.object(mq.Worker, "say", lambda worker, words: said.append(words)): self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(i)["state"] for i in (code, guide, more)], ["landed"] * 3)
        self.assertEqual((self.gates(), self.docs_runs()), (1, 1))
        self.assertEqual(self.state(guide)["docsOnly"], ["docs"])
        self.assertNotIn("gatedOn", self.state(guide))
        self.assertIn("docs lanes only (docs): no gate of that commit", mq.describe(self.state(guide)))
        for identifier in (code, more):
            self.assertNotIn("docsOnly", self.state(identifier))
            self.assertIn("gatedOn", self.state(identifier))
        self.assertEqual(self.landed_order(code, guide, more), [guide, code, more])
        self.assertTrue(any("1 docs-only entry lands first, on the docs lanes alone" in words for words in said), said)

    def both(self):
        """A branch, both, whose one commit changes doc/guide.md and code."""
        run(self.repo, "git", "checkout", "-q", "-B", "both", "origin/main")
        (self.repo / "doc").mkdir(exist_ok=True)
        (self.repo / "doc/guide.md").write_text("guide")
        (self.repo / "code").write_text("code")
        run(self.repo, "git", "add", "doc/guide.md", "code")
        run(self.repo, "git", "commit", "-qm", "Both")

    def test_one_entry_that_changes_docs_and_code_runs_every_lane(self):
        """The control: an entry is docs-only by its own paths, and one that changes code beside a document gates,
        and runs the docs lanes as well (vocaro/queuekeeper#122)."""
        self.both()
        self.commit("README.md", "readme", "readme", start="origin/main")
        both, readme = self.add("both", "readme")
        said = []
        with patch.object(mq.Worker, "say", lambda worker, words: said.append(words)): self.work()
        self.assertEqual([self.state(i)["state"] for i in (both, readme)], ["landed"] * 2)
        self.assertEqual((self.gates(), self.docs_runs()), (1, 2))
        self.assertNotIn("docsOnly", self.state(both))
        self.assertIn("gatedOn", self.state(both))
        self.assertEqual(self.state(readme)["docsOnly"], ["docs"])
        self.assertTrue(any("the batch changes documents beside code: running docs as well as the gate" in words
                            for words in said), said)

    def landed_saying(self, branch, **options):
        """What qk land prints to standard output as it queues branch, with no worker started."""
        said = io.StringIO()
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(said):
            mq.add(self.repo, branch, **options)
        return said.getvalue()

    def test_qk_land_says_which_gate_each_entry_rides(self):
        """vocaro/queuekeeper#118: an entry that changed README.md with a stylesheet and screenshots was expected to
        land as documentation and rode the full gate, which its author learned only by waiting."""
        self.both()
        self.assertRegex(self.landed_saying("both"), r"queue: \S+ rides the code gate: code is not documentation; "
                                                     r"the docs lane runs too, ahead of it, for its documents\n")
        self.commit("README.md", "readme", "readme")
        self.assertRegex(self.landed_saying("readme"), r"queue: \S+ is documentation only: lands on the docs lane, "
                                                       r"not the code gate\n")
        self.commit("app.css", "style")
        self.assertRegex(self.landed_saying("style"), r"queue: \S+ rides the code gate: app.css is not documentation\n")
        # An ungated landing says what it does instead.
        self.commit("other.css", "ungated")
        said = self.landed_saying("ungated", no_gate=True, why="an incident")
        self.assertNotIn("gate:", said)
        self.assertNotIn("documentation only", said)
        self.assertIn("lands alone on the preflight lanes, without the gate", said)

    def test_an_entry_that_changes_code_and_a_document_its_docs_lane_fails_is_sent_back(self):
        """vocaro/queuekeeper#122: on 2026-11-12 an example project's gate passed a commit that changed tooling and took
        AGENTS.md, a queue.docsOnly path, past what its docs lane allows, three times, as no gate lane held that check. The
        docs lanes run ahead of the gate, so such an entry is sent back before the gate starts."""
        self.docs_status.write_text("1")
        self.both()
        [both] = self.add("both")
        self.work()
        self.assertEqual(self.state(both)["state"], "failed")
        self.assertEqual((self.gates(), self.docs_runs()), (0, 1))
        self.assertNotIn("code", self.main_files())

    def test_the_docs_lanes_a_batch_of_documents_and_code_runs_too(self):
        lanes = {"gate": {}, "docs": {}, "notes": {}, "both": {"parallel": ["gate", "notes"]}}
        declared = {"paths": {"doc/": "no code lane reads it"}, "defaults": False}
        config = {"lanes": lanes, "queue": {"unread": declared}}
        self.assertEqual(mq.lanes_of(config, ["doc/a.md", "src/a.py"]), ["docs", "gate"])
        self.assertEqual(mq.lanes_of(config, ["src/a.py"]), ["gate"])
        # A batch of documents alone takes the docs lanes instead (docs_lanes), never these.
        self.assertEqual(mq.lanes_of(config, ["doc/a.md"]), ["gate"])
        self.assertEqual(mq.lanes_of(config), ["gate"])
        # A lane the gate runs, itself or as a group's member, runs once; queue.unread false gates as before.
        self.assertEqual(mq.lanes_of({"lanes": lanes, "queue": {"lanes": ["docs", "gate"], "unread": declared}},
                                     ["doc/a.md", "src/a.py"]), ["docs", "gate"])
        grouped = {"lanes": lanes, "queue": {"lanes": ["both"], "unread": {**declared, "lanes": ["notes"]}}}
        self.assertEqual(mq.lanes_of(grouped, ["doc/a.md", "src/a.py"]), ["both"])
        self.assertEqual(mq.lanes_of({"lanes": lanes, "queue": {"unread": False}}, ["doc/a.md", "src/a.py"]),
                         ["gate"])
        # The defaults: conventional Markdown beside code runs the docs lane, the toolkit's where there is none.
        self.assertEqual(mq.lanes_of({"lanes": {"gate": {}}}, ["README.md", "AGENTS.md", "src/a.py"]),
                         ["docs", "gate"])
        # A preflight lane runs first, and once, though the docs lanes would run it too.
        listed = {"lanes": {**lanes, "lint": {}}, "queue": {"unread": {**declared, "lanes": ["docs", "lint"]},
                                                          "preflight": ["lint"]}}
        self.assertEqual(mq.lanes_of(listed, ["doc/a.md", "src/a.py"]), ["lint", "docs", "gate"])

    def test_a_docs_lane_whose_tests_the_gate_runs_is_no_lane_of_its_own_beside_code(self):
        """vocaro/queuekeeper#694: four such lanes each waited for admission before the gate, which ran their tests
        again."""
        def suite(*words): return {"command": ["python3", "scripts/qk", "unittest", *words]}
        gate = suite("-s", "tests", "--split", "class", "--jobs", "8", "--check-clean")
        declared = {"paths": {"doc/": {"why": "only the lists test reads it", "lanes": ["lists"]}}, "defaults": False}
        both = ["doc/a.md", "src/a.py"]
        def lanes_of(lists, gate=gate, queue=None, **lanes):
            return mq.lanes_of({"lanes": {"gate": gate, "lists": lists, **lanes},
                                "queue": {"unread": declared, **(queue or {})}}, both)
        lists = {**suite("-s", "tests/", "core.test_lists"), "timeout": 60}
        self.assertEqual(lanes_of(lists), ["docs", "gate"])
        # Documents alone still run just the lanes they name.
        config = {"lanes": {"gate": gate, "lists": lists}, "queue": {"unread": declared}}
        self.assertEqual(mq.docs_lanes(config, ["doc/a.md"]), ["docs", "lists"])
        self.assertEqual(mq.gate_held(config, both, ["gate"]), {"lists": ("gate", ["core.test_lists"])})
        apart = {
            "another suite": suite("-s", "checks", "core.test_lists"),
            "other modules of the suite": suite("-s", "tests", "-p", "check*.py", "core.check_lists"),
            "another top level": suite("-s", "tests", "-t", ".", "tests.core.test_lists"),
            "no name": suite("-s", "tests"),
            "a pattern of names": suite("-s", "tests", "-k", "lists", "core.test_lists"),
            "an option no rerun knows": suite("-s", "tests", "--unadmitted", "core.test_lists"),
            "no qk unittest": {"command": ["make", "lists"]},
            "settings of its own": {**lists, "here": "it reads a file only this Mac has"},
        }
        for why, lane in apart.items():
            with self.subTest(why=why): self.assertEqual(lanes_of(lane), ["docs", "lists", "gate"])
        for why, whole in {"a gate of some tests": suite("-s", "tests", "core"), "a gate of another kind": {
                "command": ["make", "test"]}}.items():
            with self.subTest(why=why): self.assertEqual(lanes_of(lists, whole), ["docs", "lists", "gate"])
        # A gate group holds them by its one qk unittest lane, when the batch's paths select that lane.
        for inputs, expected in (("src/**", ["docs", "all"]), ("lib/**", ["docs", "lists", "all"])):
            with self.subTest(inputs=inputs):
                self.assertEqual(lanes_of(lists, {**gate, "inputs": [inputs]}, {"lanes": ["all"]},
                                          app={"command": ["make", "app"], "inputs": ["src/**"]},
                                          all={"parallel": ["gate", "app"]}), expected)

    def test_a_docs_entry_that_changes_a_path_an_older_entry_changes_waits_for_it(self):
        """Order is kept where two entries change a path in common: the docs entry waits for the older code entry,
        and then lands on the docs lanes in a round of its own, not in the code entry's gate."""
        (self.repo / "doc").mkdir(exist_ok=True)
        (self.repo / "doc/guide.md").write_text("one\ntwo\nthree\nfour\nfive\n")
        run(self.repo, "git", "add", "doc/guide.md")
        run(self.repo, "git", "commit", "-qm", "A guide")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        run(self.repo, "git", "checkout", "-q", "-B", "code", "origin/main")
        (self.repo / "doc/guide.md").write_text("ONE\ntwo\nthree\nfour\nfive\n")
        (self.repo / "code").write_text("code")
        run(self.repo, "git", "add", "doc/guide.md", "code")
        run(self.repo, "git", "commit", "-qm", "Code and its guide")
        run(self.repo, "git", "checkout", "-q", "-B", "guide", "origin/main")
        (self.repo / "doc/guide.md").write_text("one\ntwo\nthree\nfour\nFIVE\n")
        run(self.repo, "git", "commit", "-qam", "The guide alone")
        code, guide = self.add("code", "guide")
        said = []
        with patch.object(mq.Worker, "say", lambda worker, words: said.append(words)): self.work()
        self.assertEqual([self.state(i)["state"] for i in (code, guide)], ["landed"] * 2)
        # The code entry's gate runs the docs lanes too, for the guide it changes (vocaro/queuekeeper#122).
        self.assertEqual((self.gates(), self.docs_runs()), (1, 2))
        self.assertEqual(self.landed_order(code, guide), [code, guide])
        self.assertEqual(self.state(guide)["docsOnly"], ["docs"])
        self.assertTrue(any("wait for a round of their own on the docs lanes" in words for words in said), said)

    def test_an_undeclared_project_uses_the_default_docs_paths(self):
        self.publish(self.configured, "Declare nothing")
        self.commit("doc/guide.md", "guide")
        [identifier] = self.add("guide")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates(), self.docs_runs()), (0, 1))
        self.assertEqual(self.state(identifier)["docsOnly"], ["docs"])

    def test_a_path_beside_a_listed_file_or_directory_runs_every_lane(self):
        for name in ("docs/guide.md", "README.md.orig", "doc"):
            with self.subTest(name=name):
                self.counter.unlink(missing_ok=True)
                self.commit(name, name.replace("/", "-"))
                [identifier] = self.add(name.replace("/", "-"))
                self.work()
                self.assertEqual(self.state(identifier)["state"], "landed")
                self.assertEqual((self.gates(), self.docs_runs()), (1, 0))

    def test_a_file_moved_into_docs_names_the_path_it_left(self):
        self.commit("tool.py", "tool", "print('a tool')\n")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.counter.unlink(missing_ok=True)
        run(self.repo, "git", "checkout", "-q", "-B", "move", "origin/main")
        (self.repo / "doc").mkdir(exist_ok=True)
        run(self.repo, "git", "mv", "tool.py", "doc/tool.py")
        run(self.repo, "git", "commit", "-qm", "Move the tool")
        [identifier] = self.add("move")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        # The gate, for the path it left, and the docs lanes beside it, for the path it now has (#122).
        self.assertEqual((self.gates(), self.docs_runs()), (1, 1))

    def test_a_bisects_gates_look_for_docs_entries_to_land_beside_them(self):
        """The paired bisect keeps looking for docs entries while it checks for eligible isolation stacks."""
        self.commit("bad", "bad"); self.commit("code", "code"); self.commit("doc/guide.md", "guide")
        ids = self.add("bad", "code")
        docs, real = [], mq.Worker.watched

        def watch(worker, runner, config, lanes, base, head, applied, gate, **options):
            if options.get("companion") is None or docs:
                return real(worker, runner, config, lanes, base, head, applied, gate, **options)
            self.assertEqual(len(applied), 2)
            self.assertTrue(options["isolating"])
            self.assertTrue(options.get("stacks", True))
            [guide] = self.add("guide")
            docs.append(guide)
            landed = threading.Event()
            docs_beside = worker.docs_beside

            def look(config, applied):
                docs_beside(config, applied)
                if self.state(guide)["state"] == mq.LANDED:
                    landed.set()

            def gate_with_docs():
                self.assertTrue(landed.wait(stretched(30)), "the paired watcher did not land the guide")
                return gate()

            with patch.object(worker, "docs_beside", look):
                return real(worker, runner, config, lanes, base, head, applied, gate_with_docs, **options)

        with patch.object(mq.Worker, "watched", watch), patch.object(mq, "STACK_POLL", 0.05): self.work()
        self.assertEqual([self.state(i)["state"] for i in ids], [mq.FAILED, mq.LANDED])
        [guide] = docs
        self.assertEqual(self.state(guide)["docsOnly"], ["docs"])
        self.assertEqual(self.landed_order(guide, ids[1]), [guide, ids[1]])

    def test_a_failing_docs_lane_sends_the_batch_back(self):
        self.docs_status.write_text("1")
        self.commit("doc/guide.md", "guide")
        [identifier] = self.add("guide")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertEqual((self.gates(), self.docs_runs()), (0, 1))
        self.assertNotIn("doc", self.main_files())

    def test_a_branch_cannot_declare_its_own_docs(self):
        # Main has no gate lane yet, so the round reads the batch's lanes, but never its queue.unread.
        config = json.loads(json.dumps(self.configured))
        config["lanes"]["checks"] = config["lanes"].pop("gate")
        self.publish(config, "No gate lane yet")
        run(self.repo, "git", "checkout", "-q", "-B", "declare", "origin/main")
        config["queue"].update(lanes=["checks"], unread={"paths": {"queuekeeper.json": "it says so"}})
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "Declare the docs here")
        [identifier] = self.add("declare")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates(), self.docs_runs()), (1, 0))

    def test_a_hook_the_code_lanes_cover_does_not_run(self):
        # The hook is part of lanes that read none of the batch's paths, so it can say nothing new of them.
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["queue"]["hookCoveredBy"] = {"gate": "all the hook runs"}
        self.publish(config, "Opt in")
        PrePushHooks.hook(self, "exit 1")
        self.commit("doc/guide.md", "guide")
        [identifier] = self.add("guide")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates(), self.docs_runs(), PrePushHooks.runs(self)), (0, 1, []))

    def test_a_docs_only_hook_no_lane_covers_is_skipped(self):
        PrePushHooks.hook(self, "exit 0")
        self.commit("doc/guide.md", "guide")
        [identifier] = self.add("guide")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(len(PrePushHooks.runs(self)), 0)


class DocsFirst(unittest.TestCase):
    """Which waiting entries go ahead on the docs lanes (mq.docs_first), and what a code batch keeps (mq.without_docs),
    by each entry's own paths."""
    PATHS = {"code": {"src/a.py"}, "guide": {"doc/guide.md"}, "readme": {"README.md"}, "both": {"doc/guide.md", "src/b.py"},
             "shared": {"doc/shared.md"}, "pdf": {"doc/paper.pdf"}}

    def entries(self, *names, **fields):
        return [{"id": name, "state": "queued", **fields.get(name, {})} for name in names]

    def first(self, *names, config=None, **options):
        found = mq.docs_first(self.entries(*names, **options.pop("fields", {})), config or {},
                              lambda entry: self.PATHS[entry["id"]], **options)
        return [entry["id"] for entry in found]

    def test_docs_entries_go_ahead_of_code_that_changes_none_of_their_paths(self):
        self.assertEqual(self.first("code", "guide", "readme"), ["guide", "readme"])

    def test_an_older_entry_that_changes_the_same_path_keeps_its_place(self):
        self.PATHS = {**self.PATHS, "edit": {"doc/guide.md", "src/c.py"}}
        self.assertEqual(self.first("edit", "guide", "readme"), ["readme"])
        # A docs entry held back holds back the later one that changes its path too.
        self.assertEqual(self.first("edit", "guide", "readme", "both"), ["readme"])

    def test_an_entry_put_first_or_landing_ungated_or_testing_stays_in_line(self):
        fields = {"guide": {"front": True}, "readme": {"noGate": True}, "shared": {"state": "testing"}}
        self.assertEqual(self.first("guide", "readme", "shared", fields=fields), [])

    def test_an_entry_waits_for_the_entries_its_docs_lanes_failed_ahead_of(self):
        fields = {"guide": {"waitsFor": ["code"]}}
        self.assertEqual(self.first("code", "guide", fields=fields), [])
        self.assertEqual(self.first("guide", fields=fields), ["guide"])
        # Nor does it go beside the gate of the entry it waits for.
        self.assertEqual(self.first("guide", fields=fields, gating={"code"}), [])

    def test_a_gating_batch_blocks_its_paths_and_an_unread_path_of_any_kind_goes_beside_it(self):
        self.assertEqual(self.first("guide", "readme", blocked={"README.md"}), ["guide"])
        # A paper under a declared unread folder both skips the gate and carries over, so it goes beside a gate too.
        config = {"queue": {"unread": {"paths": {"doc/": "prose and papers"}}}}
        self.assertEqual(self.first("pdf", "guide", config=config, blocked={"src/a.py"}), ["pdf", "guide"])
        self.assertTrue(mq.carried_over("doc/paper.pdf", config, {"src/a.py"}))

    def test_a_code_batch_leaves_out_its_docs_entries_up_to_code_that_changes_their_paths(self):
        changed_by = lambda entry: self.PATHS[entry["id"]]
        kept = lambda *names: [entry["id"] for entry in mq.without_docs(self.entries(*names), {}, changed_by)]
        self.assertEqual(kept("code", "guide", "readme"), ["code"])
        self.assertEqual(kept("guide", "code", "both"), ["code"])
        self.assertEqual(kept("code", "pdf"), ["code", "pdf"])


class ScreenlessFirst(unittest.TestCase):
    """Which waiting entry goes ahead of a gate that waits for an unlocked screen (mq.screenless_first): one whose
    lanes need none and whose paths no older entry holds (vocaro/queuekeeper#383)."""
    PATHS = {"ui": {"app/view.py"}, "ui2": {"app/other.py"}, "core": {"src/a.py"}, "core2": {"src/b.py"},
             "both": {"src/c.py", "app/view.py"}, "guide": {"doc/guide.md"}}
    CONFIG = {"lanes": {"gate": {"inputs": ["src/**"]}, "app": {"inputs": ["app/**"], "unlockedScreen": True}},
              "queue": {"lanes": ["gate", "app"]}}

    def first(self, *names, fields=None, **options):
        entries = [{"id": name, "state": "queued", **(fields or {}).get(name, {})} for name in names]
        found = mq.screenless_first(entries, options.pop("config", self.CONFIG), lambda entry: self.PATHS[entry["id"]],
                                    **options)
        return found and found["id"]

    def test_the_oldest_entry_whose_lanes_need_no_screen_goes_ahead(self):
        self.assertEqual(self.first("ui2", "core", "core2"), "core")

    def test_an_entry_that_selects_a_lane_needing_the_screen_stays_in_line(self):
        self.assertIsNone(self.first("ui", "ui2", "both"))

    def test_an_entry_sharing_a_path_with_the_batch_or_an_older_entry_stays_in_line(self):
        self.assertIsNone(self.first("core", blocked={"src/a.py"}))
        self.PATHS = {**self.PATHS, "older": {"src/a.py", "app/x.py"}}
        self.assertIsNone(self.first("older", "core"))
        self.assertEqual(self.first("older", "core2"), "core2")

    def test_changelog_overlap_with_the_batch_or_an_older_entry_does_not_hold_back_code(self):
        self.PATHS = {**self.PATHS, "core": {"src/a.py", "CHANGELOG.md"},
                      "older": {"app/view.py", "CHANGELOG.md"}}
        self.assertEqual(self.first("core", blocked={"app/view.py", "CHANGELOG.md"}), "core")
        self.assertEqual(self.first("older", "core"), "core")
        self.assertIsNone(self.first("core", blocked={"src/a.py", "CHANGELOG.md"}))

    def test_only_the_replay_changelog_filename_exception_applies(self):
        for path in ("doc/Changelog.md", "CHANGELOG.json", "changes.md"):
            with self.subTest(path=path):
                self.PATHS = {**self.PATHS, "core": {"src/a.py", path}}
                found = self.first("core", blocked={path})
                if Path(path).name.lower() == mq.CHANGELOG:
                    self.assertEqual(found, "core")
                else:
                    self.assertIsNone(found)

    def test_an_entry_put_first_testing_or_waiting_for_the_batch_stays_in_line(self):
        for fields in ({"front": True}, {"noGate": True}, {"alone": True}, {"state": "testing"},
                       {"waitsFor": ["batch"]}):
            with self.subTest(fields=fields):
                self.assertIsNone(self.first("core", fields={"core": fields}, gating={"batch"}))

    def test_a_docs_only_entry_is_left_to_the_docs_lanes(self):
        self.assertIsNone(self.first("guide", config={**self.CONFIG, "queue": {**self.CONFIG["queue"], "unread": {
            "paths": {"doc/": "prose"}}}}))

    def test_no_entry_is_found_among_none(self):
        self.assertIsNone(self.first())


class ScreenWaitOvertaken(Fixture):
    """A batch whose lane waits for an unlocked screen holds back no entry whose lanes need none (vocaro/queuekeeper#383).
    The screen is faked by the lane's wait record, and no lane that needs one runs."""

    def setUp(self):
        super().setUp()
        self.app = self.base / "app-gates"
        config = self.config()
        config["lanes"]["gate"]["inputs"] = ["src/**"]
        config["lanes"]["app"] = {"command": ["python3", "lane.py", str(self.app), str(self.base / "app-status")],
                                  "inputs": ["app/**"], "unlockedScreen": True}
        config["queue"]["lanes"] = ["gate", "app"]
        self.publish(config, "A lane that needs an unlocked screen")
        self.counter.unlink(missing_ok=True)

    def waiting_round(self, record, later=(("src", "src/new.py"),), arrive=True):
        """One round of the entry on app/view.py whose app lane waits as record says while the entries on the later
        branches arrive; what the gate's look for an entry that goes ahead found, and the round's words."""
        self.commit("app/view.py", "app")
        self.add("app")
        looked, said = [], []
        def gate(worker, lanes, round_name, **options):
            if arrive:
                for branch, path in later:
                    self.commit(path, branch)
                    self.add(branch)
            worker.lane_now = ("app", time.time() - 60, None)
            removal = mq.Removal(worker.queue, worker.gating, first=worker.first_ungated)
            with patch.object(mq.lane_wait, "current", return_value=record):
                looked.append(removal.look())
            worker.ahead = removal.ahead
            return (mq.WITHDRAWN if removal.ahead else 0), self.base / "gate.log"
        worker = mq.Worker(mq.Queue(self.repo))
        with patch.object(mq.Worker, "gate", gate), patch.object(mq.Worker, "say", lambda _, words: said.append(words)):
            worker.round()
        return looked, said, worker

    WAIT = {"kind": "screen", "reason": "this Mac's screen is locked", "mac": "this Mac"}

    def test_an_entry_that_needs_no_screen_goes_ahead_of_the_batch_waiting_for_one(self):
        looked, said, worker = self.waiting_round(self.WAIT)
        waiting = mq.Queue(self.repo).waiting()
        batch, later = (next(entry for entry in waiting if entry["branch"] == name) for name in ("app", "src"))
        self.assertEqual((looked, worker.ahead), ([True], later["id"]))
        self.assertEqual((batch["state"], later["state"]), ("queued", "queued"))
        self.assertEqual(later["screenAhead"], [batch["id"]])
        self.assertTrue(any("goes first, as its lanes need no unlocked screen" in words for words in said), said)
        # It is the next round's batch, alone, and the batch waits behind it.
        self.assertEqual([entry["id"] for entry in mq.round_order(waiting)], [later["id"], batch["id"]])
        said.clear()
        with patch.object(mq.Worker, "say", lambda _, words: said.append(words)):
            mq.Worker(mq.Queue(self.repo)).round()
        self.assertEqual((self.state(later["id"])["state"], self.state(batch["id"])["state"]), ("landed", "queued"))
        self.assertTrue(any("ahead of the batch that waits for an unlocked screen" in words for words in said), said)
        self.assertEqual((self.gates(), self.app.exists()), (1, False))
        self.assertNotIn("screenAhead", {key for key, value in self.state(later["id"]).items() if value})

    def test_overtaking_does_not_discard_conflicting_changelog_rewording(self):
        start = "# Release notes\n\n## Unreleased\n\n- old\n"
        self.commit("CHANGELOG.md", "notes", start)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        for branch, path in (("app", "app/view.py"), ("core", "src/new.py")):
            self.commit(path, branch)
            self.commit("CHANGELOG.md", branch, start.replace("- old", f"- {branch}"), start=branch)
        older, later = self.add("app", "core", checked=False)
        queue = mq.Queue(self.repo)
        found = mq.screenless_first([queue.read(later)], ScreenlessFirst.CONFIG,
                                    lambda entry: {"src/new.py", "CHANGELOG.md"},
                                    blocked={"app/view.py", "CHANGELOG.md"}, gating={older})
        self.assertEqual(found["id"], later)
        queue.record(found, screenAhead=[older])
        mq.Worker(queue).round()
        self.assertEqual(self.state(later)["state"], "landed")
        mq.Worker(queue).round()
        self.assertEqual(self.state(older)["state"], mq.CONFLICT)
        self.assertIn("CHANGELOG.md", self.state(older)["why"])
        run(self.repo, "git", "fetch", "-q", "origin")
        self.assertEqual(run(self.repo, "git", "show", "origin/main:CHANGELOG.md").strip(),
                         start.replace("- old", "- core").strip())
        # The refused entry retains its original edit for the session to reconcile.
        self.assertEqual(run(self.repo, "git", "show", "app:CHANGELOG.md").strip(),
                         start.replace("- old", "- app").strip())

    def test_a_wait_for_anything_but_a_screen_lets_nothing_go_ahead(self):
        looked, _, worker = self.waiting_round({**self.WAIT, "kind": "admission"})
        self.assertEqual((looked, worker.ahead), ([False], None))
        self.assertFalse(any(entry.get("screenAhead") for entry in mq.Queue(self.repo).waiting()))

    def test_an_entry_that_needs_the_screen_too_waits_in_line(self):
        looked, _, worker = self.waiting_round(self.WAIT, later=(("more", "app/more.py"),))
        self.assertEqual((looked, worker.ahead), ([False], None))

    def test_an_entry_failing_ahead_of_the_batch_waits_for_it(self):
        _, _, worker = self.waiting_round(self.WAIT)
        later = next(entry for entry in mq.Queue(self.repo).waiting() if entry["branch"] == "src")
        batch = next(entry for entry in mq.Queue(self.repo).waiting() if entry["branch"] == "app")
        worker.jumped = {later["id"]: [batch["id"]]}
        self.assertTrue(worker.back_in_line([later], 1))
        self.assertEqual(self.state(later["id"])["waitsFor"], [batch["id"]])


class Riding(unittest.TestCase):
    """rides, the line qk land prints of the gate an entry will ride (vocaro/queuekeeper#118)."""

    def test_the_first_path_that_is_not_documentation_is_named(self):
        config = {"lanes": {"gate": {}}}
        self.assertEqual(mq.rides(config, {"README.md", "doc/a.md"}),
                         "is documentation only: lands on the docs lane, not the code gate")
        self.assertEqual(mq.rides(config, {"README.md", "static/app.css", "shot.png"}),
                         "rides the code gate: shot.png is not documentation; the docs lane runs too, ahead of it, "
                         "for its documents")
        listed = {"lanes": {"gate": {}, "lint": {}}, "queue": {"preflight": ["lint"]}}
        self.assertEqual(mq.rides(listed, {"doc/a.md"}),
                         "is documentation only: lands on the lint and docs lanes, not the code gate")
        self.assertEqual(mq.rides(config, set()), "rides the code gate: its commits change no file")
        self.assertEqual(mq.rides({"lanes": {"gate": {}}, "queue": {"unread": False}}, {"README.md"}),
                         "rides the code gate: main's queue.unread is false, so every entry does")

    def test_a_move_out_of_documentation_names_the_path_it_left_or_took(self):
        """Both sides of a move arrive, as docs_lanes reads them, so a document moved into source names its new path."""
        self.assertEqual(mq.rides({"lanes": {"gate": {}}}, {"doc/a.md", "src/a.md"}),
                         "rides the code gate: src/a.md is not documentation; the docs lane runs too, ahead of it, "
                         "for its documents")


class DocsCarryPolicy(unittest.TestCase):
    def test_known_inputs_override_carry_permissions_and_false_carries_nothing(self):
        excluded = {"queue": {"unread": {"paths": {"docs/": "prose unless excluded"},
                                         "exclude": {"docs/": "code reads these inputs"}, "defaults": False}}}
        self.assertFalse(mq.carried_over("docs/input.md", excluded, []))
        self.assertFalse(mq.carried_over("README.md", excluded, []))
        self.assertFalse(mq.carried_over("README.md", {"queue": {"unread": False}}, []))
        self.assertFalse(mq.carried_over("records/input.json", {"queue": {"unread": False}}, []))
        listed = {"queue": {"unread": {"paths": {"records/": "not read by code"}}}}
        self.assertTrue(mq.carried_over("README.md", listed, []))
        self.assertTrue(mq.carried_over("records/input.json", listed, []))
        self.assertFalse(mq.carried_over("records/input.json", listed, ["records/input.json"]))


class Unread(unittest.TestCase):
    """queue.unread, the one list of paths no code lane reads, which both a docs-only batch and a carry-over read, and
    the refusal of the older queue.docsOnly and queue.carryOver it replaced (vocaro/queuekeeper#189)."""
    LANES = {"gate": {"command": ["true"]}, "notes": {"command": ["true"]}}

    def parsed(self, queue):
        return configuration.parse(json.dumps({"schemaVersion": 1, "name": "demo", "lanes": self.LANES, "queue": queue}))

    def test_the_defaults_paths_exclude_and_false(self):
        cases = [({}, "README.md", True), ({}, "doc/a.md", True), ({}, "doc/a.markdown", True),
                 ({}, "AGENTS.md", True), ({}, "CLAUDE.md", True), ({}, "src/AGENTS.md", False),
                 ({}, "src/NOTES.md", False), ({}, "doc/a.png", False),
                 ({"unread": {"defaults": False}}, "AGENTS.md", False),
                 ({"unread": {"exclude": {"AGENTS.md": "a test reads it"}}}, "AGENTS.md", False),
                 ({"unread": {"paths": {"records/": "why"}}}, "records/a.json", True),
                 ({"unread": {"paths": {"records/": "why"}}}, "README.md", True),
                 ({"unread": {"paths": {"records/": "why"}, "defaults": False}}, "README.md", False),
                 ({"unread": {"exclude": {"doc/input.md": "a test reads it"}}}, "doc/input.md", False),
                 ({"unread": {"paths": {"doc/": "why"}, "exclude": {"doc/x/": "why"}}}, "doc/x/a.png", False),
                 ({"unread": False}, "README.md", False)]
        for queue, path, expected in cases:
            with self.subTest(queue=queue, path=path):
                self.assertIs(configuration.unread({"queue": queue}, path), expected)

    def test_agent_instructions_are_documentation_while_the_docs_lanes_check_them(self):
        """vocaro/queuekeeper#255: the root AGENTS.md and CLAUDE.md, which the toolkit's docs check reads as it reads
        every root Markdown file, skip the gate as conventional prose does, while queue.unread.lanes run that check:
        the implicit docs lane, or a docs lane whose command is qk's `docs check` by any path. A project's own docs
        command, docs lanes without docs, or the docs check given paths keep them gated, as do exclude and defaults."""
        toolkit = [sys.executable, "/kit/bin/qk", "--project", "/project", "docs", "check"]
        checked = [{}, {"lanes": {"docs": {"command": configuration.IMPLICIT_DOCS}}},
                   {"lanes": {"docs": {"command": toolkit}}},
                   {"queue": {"unread": {"lanes": ["docs", "notes"]}}},
                   {"queue": {"unread": {"paths": {"records/": "why"}}}}]
        for config in checked:
            for path in ("AGENTS.md", "CLAUDE.md"):
                with self.subTest(config=config, path=path):
                    self.assertTrue(configuration.unread(config, path))
                    self.assertEqual(mq.docs_lanes(config, [path, "README.md"])[0], "docs")
                    self.assertTrue(mq.carried_over(path, config, set()))
        unchecked = [{"lanes": {"docs": {"command": ["python3", "tools/check_docs.py"]}}},
                     {"lanes": {"docs": {"command": ["python3", "scripts/qk", "docs", "check", "README.md"]}}},
                     {"lanes": {"docs": {"parallel": ["notes"]}}},
                     {"queue": {"unread": {"lanes": ["notes"]}}},
                     {"queue": {"unread": {"defaults": False, "paths": {"records/": "why"}}}},
                     {"queue": {"unread": {"exclude": {"CLAUDE.md": "a test reads it",
                                                       "AGENTS.md": "a test reads it"}}}},
                     {"queue": {"unread": False}}]
        for config in unchecked:
            for path in ("AGENTS.md", "CLAUDE.md"):
                with self.subTest(config=config, path=path):
                    self.assertFalse(configuration.unread(config, path))
                    self.assertIsNone(mq.docs_lanes(config, [path]))
                    self.assertFalse(mq.carried_over(path, config, set()))
        # Only the root files: agent instructions elsewhere are no root Markdown the docs check reads by default.
        for path in ("src/CLAUDE.md", "agents/AGENTS.md", ".claude/CLAUDE.md", "AGENTS.md.orig", "agents.md"):
            with self.subTest(path=path): self.assertIsNone(mq.docs_lanes({}, [path]))
        # Beside code, the docs lane runs ahead of the gate, as for a README (vocaro/queuekeeper#122).
        self.assertEqual(mq.lanes_of({"lanes": {"gate": {}}}, ["CLAUDE.md", "src/a.py"]), ["docs", "gate"])

    def test_one_reading_decides_both_a_gate_skip_and_a_carry_over(self):
        for queue in ({}, {"unread": {"paths": {"records/": "why"}}}, {"unread": False},
                      {"unread": {"paths": {"doc/": "why", "records/": "why"}, "defaults": False}}):
            config = {"queue": queue}
            for path in ("README.md", "AGENTS.md", "doc/a.md", "doc/a.png", "records/a.json", "src/a.py"):
                with self.subTest(queue=queue, path=path):
                    self.assertEqual(mq.docs_lanes(config, [path]) is not None, mq.carried_over(path, config, set()))

    def test_the_older_settings_are_refused_with_the_unread_to_give(self):
        """historical issue 504 moved every project to queue.unread, so queue.docsOnly and queue.carryOver are
        refused, as retired() refuses buildHost, each saying the queue.unread that reads the same, or the choice to
        make where none does (vocaro/queuekeeper#189)."""
        self.assertEqual(configuration.unread_declared({}), {})
        cases = [({"carryOver": {"records/": "why"}},
                  'queuekeeper.json gives queue.carryOver, which queue.unread replaced (vocaro/queuekeeper#189): give '
                  '"queue": {"unread": {"paths": {"records/": "why"}}} in its place'),
                 ({"docsOnly": {"paths": {"doc/": "a"}, "lanes": ["notes"], "exclude": {"doc/x.md": "b"}},
                   "carryOver": {"records/": "c"}},
                  'gives queue.docsOnly and queue.carryOver, which queue.unread replaced (vocaro/queuekeeper#189): give '
                  '"queue": {"unread": {"defaults": false, "exclude": {"doc/x.md": "b"}, "lanes": ["notes"], '
                  '"paths": {"doc/": "a", "records/": "c"}}} in its place'),
                 ({"docsOnly": {"paths": {"doc/": "a"}, "lanes": ["docs"]}},
                  '"queue": {"unread": {"defaults": false, "paths": {"doc/": "a"}}}'),
                 ({"docsOnly": False}, '"queue": {"unread": false}'),
                 ({"docsOnly": False, "carryOver": {"records/": "why"}},
                  "cannot say both that every batch gates and that records/ carries over: give "
                  '"queue": {"unread": false} to carry nothing over, or {"unread": {"paths": {"records/": "why"}, '
                  '"defaults": false}} to let those paths also skip the gate'),
                 ({"docsOnly": True}, "move each path into queue.unread.paths"),
                 ({"carryOver": ["records/"]}, "move each path into queue.unread.paths"),
                 ({"unread": {}, "carryOver": {"records/": "why"}}, "gives queue.carryOver, which queue.unread replaced")]
        for queue, said in cases:
            with self.subTest(queue=queue):
                with self.assertRaises(ValueError) as refused: self.parsed(queue)
                self.assertIn(said, str(refused.exception))

    def test_the_lanes_a_batch_of_unread_paths_runs(self):
        config = {"lanes": self.LANES, "queue": {"unread": {"lanes": ["notes"]}}}
        self.assertEqual(mq.docs_lanes(config, ["doc/a.md"]), ["notes"])
        self.assertIsNone(mq.docs_lanes(config, ["doc/a.md", "src/a.py"]))
        self.assertIsNone(mq.docs_lanes({"queue": {"unread": False}}, ["doc/a.md"]))

    def test_a_path_names_the_few_lanes_that_read_it(self):
        """vocaro/queuekeeper#27: a batch of plain unread paths runs the docs lanes, one that changes a path naming
        lanes runs those too, and one beside a path a code lane reads gates. A path naming lanes never carries over,
        since those lanes read it."""
        laned = {"why": "the privacy check reads it", "lanes": ["notes"]}
        config = {"lanes": self.LANES, "queue": {"unread": {"paths": {"doc/release/": laned, "records/": "why"},
                                                            "exclude": {"doc/release/input.md": "a test reads it"}}}}
        self.assertEqual(mq.docs_lanes(config, ["doc/a.md", "records/a.json"]), ["docs"])
        self.assertEqual(mq.docs_lanes(config, ["doc/a.md", "doc/release/b.md"]), ["docs", "notes"])
        self.assertIsNone(mq.docs_lanes(config, ["doc/release/b.md", "src/a.py"]))
        self.assertIsNone(mq.docs_lanes(config, ["doc/release/input.md"]))
        self.assertEqual(configuration.unread_named(config, ["doc/a.md", "doc/release/b.md"]),
                         {"notes": {"doc/release/": "the privacy check reads it"}})
        self.assertTrue(mq.carried_over("records/a.json", config, set()))
        self.assertFalse(mq.carried_over("doc/release/b.md", config, set()))
        self.assertIn("rides the code gate", mq.rides(config, ["doc/release/b.md", "src/a.py"]))
        self.assertEqual(mq.rides(config, ["doc/release/b.md"]),
                         "is documentation only: lands on the docs and notes lanes, not the code gate, "
                         "main's queue.unread.paths naming notes for doc/release/ (the privacy check reads it)")
        self.assertEqual(configuration.landing_lanes(self.LANES, config["queue"])["notes"],
                         "a docs-only batch that changes doc/release/ runs it, by queue.unread.paths")
        self.assertEqual(self.parsed(config["queue"])["queue"]["unread"], config["queue"]["unread"])
        for bad in ({"why": "w"}, {"why": "", "lanes": ["notes"]}, {"why": "w", "lanes": ["gate"]},
                    {"why": "w", "lanes": ["absent"]}, {"why": "w", "lanes": []}, {"why": "w", "lanes": ["notes"], "x": 1}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "queue.unread"):
                self.parsed({"unread": {"paths": {"doc/release/": bad}}})
        with self.assertRaisesRegex(ValueError, "queue.unread"):
            self.parsed({"unread": {"exclude": {"doc/x.md": laned}}})

    def test_the_configuration_is_checked(self):
        for declared in (False, {}, {"paths": {"records/": "why"}}, {"lanes": ["notes"]}, {"defaults": True},
                         {"paths": {"doc/": "why"}, "exclude": {"doc/x.md": "why"}, "defaults": False}):
            with self.subTest(declared=declared):
                self.assertEqual(self.parsed({"unread": declared})["queue"]["unread"], declared)
        for bad in (True, [], {"other": 1}, {"paths": {"doc/": ""}}, {"paths": ["doc/"]}, {"exclude": {" ": "why"}},
                    {"lanes": []}, {"lanes": ["gate"]}, {"lanes": ["absent"]}, {"lanes": ["notes", "notes"]},
                    {"defaults": "no"}, {"defaults": False}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "queue.unread"):
                self.parsed({"unread": bad})

    def test_only_main_gives_it(self):
        self.assertIn("unread", mq.MAIN_ONLY)
        batch = mq.as_batch({"queue": {"unread": {"paths": {"src/": "a branch's claim"}}}})
        self.assertEqual(batch["queue"], {})

    def test_doctor_warns_of_a_carry_over_check_that_can_never_run(self):
        """A queue.carryOverChecks entry limited to paths queue.unread.paths names lanes for never runs: such a path
        never carries over, so main gaining it gates again, and a batch of it runs those lanes. ExamplePDF dropped
        two such entries by hand (vocaro/queuekeeper#189); qk doctor now names them."""
        laned = {"why": "the measurement check reads it", "lanes": ["notes"]}
        check = {"command": ["python3", "check.py", "--base", "{base}"], "paths": ["measurements/"]}
        config = {"lanes": self.LANES, "queue": {"unread": {"paths": {"measurements/": laned, "records/": "why"}},
                                                 "carryOverChecks": [check]}}
        [warned] = configuration.unrun_carry_checks(config)
        self.assertIn("queue.carryOverChecks runs python3 check.py --base '{base}' only on a move of measurements/",
                      warned)
        self.assertEqual(mq.carry_checks(config, [path for path in ("measurements/a.json", "records/a.json")
                                                  if mq.carried_over(path, config, set())], "base"), [])
        # A check that also runs on other moves, on a plain unread path, on none or under a path an exclude keeps for
        # the code gate, can run.
        for paths in (["measurements/", "records/"], ["records/"], None, ["measurements/x/"]):
            with self.subTest(paths=paths):
                other = {"command": ["true"], **({"paths": paths} if paths else {})}
                queue = {**config["queue"], "carryOverChecks": [other]}
                if paths == ["measurements/x/"]:
                    queue["unread"] = {**queue["unread"], "exclude": {"measurements/x/input.json": "a test reads it"}}
                self.assertEqual(configuration.unrun_carry_checks({**config, "queue": queue}), [])
        self.assertEqual(configuration.unrun_carry_checks({"queue": {"unread": False, "carryOverChecks": [check]}}), [])
        self.assertEqual(self.parsed(config["queue"])["queue"]["carryOverChecks"], [check])

    def test_the_schema_knows_the_setting(self):
        schema = json.loads((ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        queue = schema["properties"]["queue"]["properties"]
        self.assertEqual(set(queue["unread"]["properties"]), {"paths", "exclude", "lanes", "defaults"})
        self.assertEqual(queue["unread"]["properties"]["lanes"]["items"]["not"], {"const": "gate"})
        laned = queue["unread"]["properties"]["paths"]["additionalProperties"]["oneOf"][1]
        self.assertEqual((set(laned["properties"]), laned["properties"]["lanes"]["items"]["not"]),
                         ({"why", "lanes"}, {"const": "gate"}))
        self.assertFalse({"docsOnly", "carryOver"} & set(queue))


class DefaultDocsOnly(Fixture):
    def test_conventional_markdown_uses_implicit_docs_and_skips_code_and_hook(self):
        self.ran = self.base / "hook-runs"
        PrePushHooks.hook(self, "exit 1")
        self.commit("doc/guide.md", "guide", "# Guide\n")
        [identifier] = self.add("guide")
        self.assertEqual(self.work(), 0)
        state = self.state(identifier)
        self.assertEqual(state["state"], "landed")
        self.assertEqual(state["docsOnly"], ["docs"])
        self.assertEqual(self.gates(), 0)
        self.assertNotIn("gatedOn", state)
        self.assertEqual(PrePushHooks.runs(self), [])
        logs = list(mq.Queue(self.repo).logs.glob("*-docs.log"))
        self.assertTrue(logs)
        self.assertIn("Documentation checks passed", logs[-1].read_text())

    def test_a_docs_entry_that_fails_ahead_of_older_code_waits_for_it_and_then_lands(self):
        """A document that links to a file an older code entry adds fails its docs lanes ahead of it: it goes back in
        line behind that entry, rather than being sent back, and then lands on the docs lanes on top of it."""
        self.commit("tool.py", "tool", "print('a tool')\n")
        self.commit("docs/guide.md", "guide", "[the tool](../tool.py)\n")
        tool, guide = self.add("tool", "guide")
        self.work()
        self.assertEqual([self.state(i)["state"] for i in (tool, guide)], ["landed"] * 2)
        self.assertEqual(self.state(guide)["waitsFor"], [tool])
        self.assertEqual(self.state(guide)["docsOnly"], ["docs"])
        self.assertEqual(self.gates(), 1)

    def test_a_docs_only_batch_does_not_wait_behind_a_whole_host_lane(self):
        """historical issue 394: a docs-only batch's preflight lane and the toolkit's docs check run unadmitted under
        DOCS_CHECK_LIMIT, so a whole-host lane holding this Mac does not hold them back. The old worker ran them through
        qk run's admission, which waited until the holder let go: here, after PATIENCE, which fails the test."""
        from queuekeeper import resources
        slots = self.base / "slots"
        environment = {"HEAVY_SLOT_DIR": str(slots), "HEAVY_SLOTS": "2", "HEAVY_SLOTS_MAX": "3",
                       "HEAVY_SETTLE_SECONDS": "0"}
        held, release, released_early = threading.Event(), threading.Event(), []
        def hold():
            with contextlib.redirect_stderr(io.StringIO()), resources.Admission("gate", whole_host=True, timeout=0):
                held.set()
                if not release.wait(stretched(60)): released_early.append(True)
        self.preflight_check()
        self.commit("doc/guide.md", "guide", "# Guide\n")
        [identifier] = self.add("guide")
        with patch.dict(os.environ, environment):
            holder = threading.Thread(target=hold, name="whole-host lane", daemon=True)
            holder.start()
            self.assertTrue(held.wait(stretched(30)))
            os.environ.pop(resources.TOKEN, None)  # the worker is no work nested in the holder's admission
            said = io.StringIO()
            try:
                with contextlib.redirect_stdout(said): self.assertEqual(self.work(), 0)
            finally:
                release.set()
                holder.join()
        self.assertEqual(released_early, [], said.getvalue())
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.state(identifier)["docsOnly"], ["check", "docs"])
        for lane in ("check", "docs"):
            self.assertIn(f"{lane} exited 0 in the queue's checkout, unadmitted, as a check that takes seconds",
                          said.getvalue())

    def test_a_docs_check_that_reaches_its_limit_runs_admitted(self):
        """The control: a check that does not end within DOCS_CHECK_LIMIT runs again through qk run, admitted."""
        self.commit("doc/guide.md", "guide", "# Guide\n")
        [identifier] = self.add("guide")
        real = mq.processes.run
        def slow(command, **options):
            if command == mq.IMPLICIT_DOCS: raise mq.processes.TimedOut("the fixture's slow check")
            return real(command, **options)
        said = io.StringIO()
        with patch.object(mq.processes, "run", slow), contextlib.redirect_stdout(said): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIn(f"docs: did not end unadmitted within {mq.DOCS_CHECK_LIMIT}s", said.getvalue())
        self.assertIn("docs exited 0 on this Mac", said.getvalue())

    def test_a_code_batch_checks_its_preflight_lane_and_docs_while_every_slot_is_held(self):
        """vocaro/queuekeeper#169: a batch that changes code runs its preflight lane and docs check unadmitted too, so they
        end while a whole-host lane holds this Mac, and only its gate waits. The old worker ran them through qk run's
        admission: on 2026-11-15 a round waited 34 min 33 s to check spelling. Here the holder lets go only once both
        have ended, or after PATIENCE, which fails the test."""
        from queuekeeper import resources
        environment = {"HEAVY_SLOT_DIR": str(self.base / "slots"), "HEAVY_SLOTS": "2", "HEAVY_SLOTS_MAX": "3",
                       "HEAVY_SETTLE_SECONDS": "0"}
        ended = "{} exited 0 in the queue's checkout, unadmitted, as a check that takes seconds"
        held, release, said, lock = threading.Event(), threading.Event(), [], threading.Lock()
        checked = threading.Event()
        def hold():
            with contextlib.redirect_stderr(io.StringIO()), resources.Admission("gate", whole_host=True, timeout=0):
                held.set()
                release.wait(stretched(120))
        def say(_, words):
            with lock: said.append(words)
            # Before the gate asks for admission, so the holder is still there when both checks have ended.
            if words == ended.format("docs"):
                checked.set()
                release.set()
        self.preflight_check()
        self.commit("tool.py", "tool", "print('a tool')\n")
        run(self.repo, "git", "checkout", "-q", "tool")
        (self.repo / "doc").mkdir(exist_ok=True)
        (self.repo / "doc/guide.md").write_text("# Guide\n")
        run(self.repo, "git", "add", "doc/guide.md")
        run(self.repo, "git", "commit", "-qm", "Add a guide beside the tool")
        [identifier] = self.add("tool")
        with patch.dict(os.environ, environment):
            holder = threading.Thread(target=hold, name="whole-host lane", daemon=True)
            holder.start()
            self.assertTrue(held.wait(stretched(30)))
            os.environ.pop(resources.TOKEN, None)  # the worker is no work nested in the holder's admission
            watchdog = threading.Timer(stretched(60), release.set)  # the old worker: let its preflight lane go
            watchdog.start()
            try:
                with patch.object(mq.Worker, "say", say), patch.object(mq.Worker, "stack"), \
                        patch.object(mq.Worker, "docs_beside"):
                    self.assertEqual(self.work(), 0)
            finally:
                watchdog.cancel()
                release.set()
                holder.join()
        self.assertTrue(checked.is_set(), said)
        self.assertEqual(said.index(ended.format("check")) + 2, said.index(ended.format("docs")), said)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertNotIn("docsOnly", self.state(identifier))
        self.assertEqual(self.gates(), 1)
        # Only the gate went through qk run, which says where it ran.
        self.assertEqual([words.split()[0] for words in said if " exited 0 on this Mac" in words], ["gate"], said)

    def test_a_code_batchs_check_that_reaches_its_limit_runs_admitted(self):
        """The control: a code batch's check that does not end within DOCS_CHECK_LIMIT runs again through qk run."""
        self.preflight_check()
        self.commit("tool.py", "tool", "print('a tool')\n")
        [identifier] = self.add("tool")
        real, started = mq.processes.run, []
        def slow(command, **options):
            started.append(list(command))
            if command == ["python3", "check.py"]:
                self.assertEqual(options["timeout"], mq.DOCS_CHECK_LIMIT)
                raise mq.processes.TimedOut("the fixture's slow check")
            return real(command, **options)
        said = io.StringIO()
        with patch.object(mq.processes, "run", slow), contextlib.redirect_stdout(said): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(started[:3], [["python3", "check.py"], ["python3", "scripts/qk", "run", "check"],
                                       ["python3", "scripts/qk", "run", "gate"]])
        self.assertIn(f"check: did not end unadmitted within {mq.DOCS_CHECK_LIMIT}s", said.getvalue())
        self.assertIn("check exited 0 on this Mac", said.getvalue())
        self.assertEqual(self.gates(), 1)

    def test_the_gate_lane_is_never_a_code_batchs_unadmitted_check(self):
        """A lane main names as its gate takes admission, though it is a preflight lane or the docs check too."""
        config = self.config()
        self.assertEqual(mq.quick_lanes(config, code=True), {"docs"})
        config["lanes"]["lint"], config["queue"]["preflight"] = {"command": ["true"]}, ["lint"]
        self.assertEqual(mq.quick_lanes(config, code=True), {"lint", "docs"})
        config["queue"]["lanes"] = ["docs", "gate"]
        self.assertEqual(mq.quick_lanes(config, code=True), {"lint"})
        self.assertEqual(mq.quick_lanes(config), {"lint", "docs"})
        config["queue"]["preflight"], config["queue"]["lanes"] = ["gate"], None
        self.assertEqual(mq.quick_lanes(config, code=True), {"docs"})

    def test_a_removed_entry_stops_an_unadmitted_check_which_says_nothing_of_its_limit(self):
        worker = mq.Worker(mq.Queue(self.repo))
        worker.checkout = self.repo
        cancel, said = threading.Event(), []
        cancel.set()
        with patch.object(mq.Worker, "say", lambda _, words: said.append(words)), \
                patch.object(mq.Worker, "implicit", return_value=[sys.executable, "-c", "import time; time.sleep(600)"]):
            self.assertIsNone(worker.quick("docs", self.base / "docs.log", cancel))
        self.assertEqual(said, [])

    def test_a_project_docs_lane_of_its_own_is_admitted(self):
        """A docs lane whose command is not the toolkit's has a cost queuekeeper cannot know, so it runs admitted."""
        config = self.config()
        config["lanes"]["docs"] = {"command": ["python3", "scripts/qk", "docs", "check", "--strict"]}
        worker = mq.Worker(mq.Queue(self.repo))
        worker.checkout = self.base / "checkout"
        worker.checkout.mkdir()
        (worker.checkout / "queuekeeper.json").write_text(json.dumps(config))
        with patch.object(mq.processes, "run") as run_:
            self.assertIsNone(worker.quick("docs", self.base / "docs.log"))
            self.assertIsNone(worker.quick("gate", self.base / "gate.log"))
        run_.assert_not_called()

    # ExampleLayout's docs lane: its own command, light, with a timeout of 10 s (vocaro/queuekeeper#255).
    ENG_DOCS = {"command": ["python3", "scripts/eng", "docs", "check"], "resource": "light", "timeout": 10}
    LINKS = {"command": ["python3", "links.py"], "resource": "light", "timeout": 30}

    def quick_project(self, docs=None, links=None, listed=True):
        """Give main scripts/eng and links.py, checks that pass, a docs lane docs, and a lane links, which a docs-only
        batch runs too and queue.quick lists when listed. Return main's configuration."""
        (self.repo / "scripts").mkdir(exist_ok=True)
        for name in ("scripts/eng", "links.py"):
            (self.repo / name).write_text("print('Documentation checks passed')\n")
            run(self.repo, "git", "add", name)
        config = self.config()
        config["lanes"]["docs"] = docs or self.ENG_DOCS
        config["lanes"]["links"] = links or self.LINKS
        config.setdefault("queue", {})["unread"] = {"lanes": ["docs", "links"] if listed else ["docs"]}
        if listed: config["queue"]["quick"] = ["links"]
        self.publish(config, "Add quick checks")
        return config

    def quick_worker(self, config):
        worker = mq.Worker(mq.Queue(self.repo))
        worker.checkout = self.base / "checkout"
        worker.checkout.mkdir(exist_ok=True)
        (worker.checkout / "queuekeeper.json").write_text(json.dumps(config))
        return worker

    def beside_whole_host(self):
        """Work the queue while a whole-host lane holds this Mac, as in
        test_a_docs_only_batch_does_not_wait_behind_a_whole_host_lane: the holder lets go after PATIENCE, which fails
        the test, so only work run unadmitted ends before it. What the worker said."""
        from queuekeeper import resources
        environment = {"HEAVY_SLOT_DIR": str(self.base / "slots"), "HEAVY_SLOTS": "2", "HEAVY_SLOTS_MAX": "3",
                       "HEAVY_SETTLE_SECONDS": "0"}
        held, release, released_early = threading.Event(), threading.Event(), []
        def hold():
            with contextlib.redirect_stderr(io.StringIO()), resources.Admission("gate", whole_host=True, timeout=0):
                held.set()
                if not release.wait(stretched(60)): released_early.append(True)
        with patch.dict(os.environ, environment):
            holder = threading.Thread(target=hold, name="whole-host lane", daemon=True)
            holder.start()
            self.assertTrue(held.wait(stretched(30)))
            os.environ.pop(resources.TOKEN, None)  # the worker is no work nested in the holder's admission
            said = io.StringIO()
            try:
                with contextlib.redirect_stdout(said): self.assertEqual(self.work(), 0)
            finally:
                release.set()
                holder.join()
        self.assertEqual(released_early, [], said.getvalue())
        return said.getvalue()

    def test_a_quick_check_runs_beside_a_whole_host_lane(self):
        """vocaro/queuekeeper#255: a lane queue.quick lists, light, one command with a timeout of a minute or less, runs
        unadmitted as the docs check does, so a whole-host lane holding this Mac does not hold it back."""
        self.quick_project()
        self.commit("doc/guide.md", "guide", "# Guide\n")
        [identifier] = self.add("guide")
        said = self.beside_whole_host()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.state(identifier)["docsOnly"], ["docs", "links"])
        for lane in ("docs", "links"):
            self.assertIn(f"{lane} exited 0 in the queue's checkout, unadmitted, as a check that takes seconds", said)

    def test_a_projects_light_docs_lane_runs_beside_a_whole_host_lane(self):
        """vocaro/queuekeeper#255: on 2026-11-23 ExampleLayout's docs lane, `python3 scripts/eng docs check`, light with
        a timeout of 10 s, waited 25m29s for admission behind whole-host work, since only `qk docs check` ran
        unadmitted. A project's own docs lane that is a quick check needs no listing in queue.quick."""
        self.quick_project(listed=False)
        self.commit("doc/guide.md", "guide", "# Guide\n")
        [identifier] = self.add("guide")
        real, started = mq.processes.run, []
        def recorded(command, **options):
            started.append(list(command))
            return real(command, **options)
        with patch.object(mq.processes, "run", recorded): said = self.beside_whole_host()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIn(["python3", "scripts/eng", "docs", "check"], started)
        self.assertIn("docs exited 0 in the queue's checkout, unadmitted, as a check that takes seconds", said)

    def test_a_quick_check_that_reaches_its_limit_runs_admitted(self):
        """The control: a quick check that does not end within DOCS_CHECK_LIMIT runs again through qk run, admitted."""
        self.quick_project()
        self.commit("doc/guide.md", "guide", "# Guide\n")
        [identifier] = self.add("guide")
        real, started = mq.processes.run, []
        def slow(command, **options):
            started.append(list(command))
            if command == ["python3", "links.py"]:
                self.assertEqual(options["timeout"], mq.DOCS_CHECK_LIMIT)
                raise mq.processes.TimedOut("the fixture's slow check")
            return real(command, **options)
        said = io.StringIO()
        with patch.object(mq.processes, "run", slow), contextlib.redirect_stdout(said): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIn(["python3", "scripts/qk", "run", "links"], started)
        self.assertIn(f"links: did not end unadmitted within {mq.DOCS_CHECK_LIMIT}s", said.getvalue())
        self.assertIn("links exited 0 on this Mac", said.getvalue())

    def test_a_lane_that_is_no_quick_check_takes_admission(self):
        """A docs lane that is heavy, has no timeout or one over a minute, or is a group of lanes, runs through qk run,
        admitted, and so does a lane queue.quick lists on main that the batch's own configuration made heavy or
        stopped listing."""
        config = self.config()
        config["lanes"].update(member={"command": ["true"]}, links=self.LINKS)
        config.setdefault("queue", {})["quick"] = ["links"]
        eng = self.ENG_DOCS["command"]
        self.assertEqual(self.quick_worker({**config, "lanes": {**config["lanes"], "docs": self.ENG_DOCS}})
                         .quick_command("docs"), eng)
        self.assertEqual(self.quick_worker(config).quick_command("links"), ["python3", "links.py"])
        for what, docs in {"heavy": {**self.ENG_DOCS, "resource": "heavy"},
                           "no resource": {"command": eng, "timeout": 10},
                           "no timeout": {"command": eng, "resource": "light"},
                           "a long timeout": {**self.ENG_DOCS, "timeout": 61},
                           "whole host": {**self.ENG_DOCS, "wholeHost": True},
                           "a group": {"parallel": ["member"], "resource": "light"}}.items():
            with self.subTest(what):
                links = docs if "parallel" in docs else {**docs, "command": ["python3", "links.py"]}
                lanes = {**config["lanes"], "docs": docs, "links": links}
                # Configuration refuses queue.quick listing such a lane, so a batch that made it so lists it no longer
                # though main does; the batch's configuration parses, so that no lane is refused only for a failed load.
                with self.assertRaisesRegex(ValueError, "queue.quick names links"):
                    configuration.parse(json.dumps({**config, "lanes": lanes}))
                batch = {**config, "lanes": lanes, "queue": {}}
                configuration.parse(json.dumps(batch))
                worker = self.quick_worker(batch)
                self.assertIsNone(worker.quick_command("docs"))
                self.assertIsNone(worker.quick_command("links"))
        self.assertIsNone(self.quick_worker({**config, "queue": {}}).quick_command("links"))
        # Main's own: quick_lanes names the lane for a docs-only batch and a code batch alike.
        self.assertEqual(mq.quick_lanes(config), {"docs", "links"})
        self.assertEqual(mq.quick_lanes(config, code=True), {"docs", "links"})
        # And through a round: a docs lane with a timeout over a minute waits for admission.
        self.quick_project(docs={**self.ENG_DOCS, "timeout": 120})
        self.commit("doc/guide.md", "guide", "# Guide\n")
        [identifier] = self.add("guide")
        real, started = mq.processes.run, []
        def recorded(command, **options):
            started.append(list(command))
            return real(command, **options)
        said = io.StringIO()
        with patch.object(mq.processes, "run", recorded), contextlib.redirect_stdout(said): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertNotIn(eng, started)
        self.assertIn(["python3", "scripts/qk", "run", "docs"], started)
        self.assertIn("docs exited 0 on this Mac", said.getvalue())
        self.assertIn("links exited 0 in the queue's checkout, unadmitted", said.getvalue())

    def test_broken_links_in_the_default_docs_folder_are_rejected(self):
        self.commit("docs/guide.md", "guide", "[missing](missing.md)\n")
        [identifier] = self.add("guide")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertEqual(self.gates(), 0)
        self.assertNotIn("docs", self.main_files())

    def test_an_agent_file_only_change_lands_on_the_docs_check_without_the_gate(self):
        """vocaro/queuekeeper#255: on 2026-11-23 removing ExampleLayout's CLAUDE.md, which only its docs lane checks,
        waited for the full gate. The root agent instructions count as documentation while the toolkit's docs check
        is the docs lane, so removing CLAUDE.md and editing AGENTS.md lands on that check alone, and a broken link in
        AGENTS.md comes back from it, never reaching the gate."""
        run(self.repo, "git", "fetch", "-q", "origin")
        run(self.repo, "git", "checkout", "-q", "-B", "agents", "origin/main")
        run(self.repo, "git", "rm", "-q", "CLAUDE.md")
        (self.repo / "AGENTS.md").write_text("# Fixture\n\nRead the [guide](README.md).\n")
        (self.repo / "README.md").write_text("# Guide\n")
        run(self.repo, "git", "add", "AGENTS.md", "README.md")
        run(self.repo, "git", "commit", "-qm", "Keep one agent entry")
        [landed] = self.add("agents")
        self.work()
        self.assertEqual(self.state(landed)["state"], "landed")
        self.assertEqual(self.state(landed)["docsOnly"], ["docs"])
        self.assertEqual(self.gates(), 0)
        self.assertNotIn("CLAUDE.md", self.main_files())
        self.commit("AGENTS.md", "broken", "# Fixture\n\n[missing](missing.md)\n")
        [broken] = self.add("broken")
        self.work()
        self.assertEqual(self.state(broken)["state"], "failed")
        self.assertEqual(self.gates(), 0)

    def test_a_preflight_finding_in_default_docs_is_rejected(self):
        # A docs-only batch runs the project's preflight lane before its docs lanes, never the gate.
        self.preflight_check()
        self.commit("README.md", "guide", FLAGGED)
        [identifier] = self.add("guide")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertEqual(self.gates(), 0)
        self.assertNotIn("README.md", self.main_files())

    def test_false_disables_defaults_and_keeps_code_gate_and_hook(self):
        config = self.config()
        config["queue"]["unread"] = False
        self.publish(config)
        self.ran = self.base / "hook-runs"
        PrePushHooks.hook(self, "exit 0")
        self.commit("README.md", "guide", "# Guide\n")
        [identifier] = self.add("guide")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertNotIn("docsOnly", self.state(identifier))
        self.assertEqual(self.gates(), 1)
        self.assertEqual(len(PrePushHooks.runs(self)), 1)

    def test_an_explicit_excluded_document_keeps_the_code_gate(self):
        config = self.config()
        config["queue"]["unread"] = {"paths": {"guides/": "prose"}, "defaults": False,
                                      "exclude": {"guides/input.md": "a test reads this fixture"}}
        self.publish(config)
        self.commit("guides/input.md", "input", "# Input\n")
        [identifier] = self.add("input")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertNotIn("docsOnly", self.state(identifier))
        self.assertEqual(self.gates(), 1)

    def test_default_classification_keeps_code_configuration_and_fixtures_gated(self):
        config = self.config()
        for path in ("README.md", "CONTRIBUTING.md", "CHANGELOG.md", "doc/guide.md", "docs/guide.md",
                     "doc/apple/topic.md", "docs/topic.markdown", "AGENTS.md", "CLAUDE.md"):
            with self.subTest(path=path):
                self.assertEqual(mq.docs_lanes(config, [path]), ["docs"])
                self.assertIsNone(mq.docs_lanes(config, [path, "src/code.py"]))
        # guides/ and knowledge/ are no default: a project that keeps documents there names them in
        # queue.unread.paths, which adds to the defaults (vocaro/queuekeeper#106).
        for path in ("queuekeeper.json", "doc/config.json", "docs/code.py", "tests/input.md", "src/input.md",
                     "guides/guide.md", "guides/topic.markdown", "knowledge/apple/topic.md",
                     "agents/core.md", "src/CLAUDE.md", ".claude/CLAUDE.md", ".github/workflows/check.yml",
                     "README.md.orig"):
            with self.subTest(path=path): self.assertIsNone(mq.docs_lanes(config, [path]))
        # One reading answers both questions, so main changing such a guide gates a passed batch again, where a
        # default document carries over; a project that names the folder gets both back, beside the defaults.
        self.assertTrue(mq.carried_over("doc/guide.md", config, set()))
        named = {**config, "queue": {**config.get("queue", {}), "unread": {"paths": {"guides/": "prose"}}}}
        for path in ("guides/guide.md", "knowledge/apple/topic.md"):
            with self.subTest(carried=path): self.assertFalse(mq.carried_over(path, config, set()))
        self.assertEqual(mq.docs_lanes(named, ["guides/guide.md", "doc/guide.md"]), ["docs"])
        self.assertTrue(mq.carried_over("guides/guide.md", named, set()))
        self.assertIsNone(mq.docs_lanes(named, ["knowledge/apple/topic.md"]))
        self.assertIsNone(mq.docs_lanes(config, []))
        self.assertEqual(configuration.lane_to_run(config, "docs", self.repo)["command"], configuration.IMPLICIT_DOCS)

    def test_queuekeepers_own_guides_are_unread_by_the_default(self):
        """Queuekeeper keeps its guides under doc/, so the default takes them, and only their Markdown, with no
        older queue.docsOnly or queue.carryOver; nothing is left at guides/, which is no default folder (vocaro/queuekeeper#106).
        Its queue.unread keeps the defaults and adds the README assets and screenshot script (vocaro/queuekeeper#127).
        Paths a test reads name the lanes of those tests, which a docs-only batch changing them runs in place of the
        code gate and never carries over. The repository-wide rules are a preflight lane, which runs first on every batch."""
        own = configuration.load(ROOT)
        always = ["repository-rules", "docs"]
        self.assertEqual(configuration.DOCS_FOLDERS, ("doc/", "docs/"))
        self.assertFalse({"docsOnly", "carryOver"} & set(own.get("queue", {})))
        self.assertEqual(set(own["queue"]["unread"]), {"paths"})
        checked = {
            "doc/user_guide.md": ["setup-examples", "plugin-lists", "package-guides", "documented-modules"],
            "doc/developer_guide.md": ["setup-examples", "plugin-lists", "package-guides", "documented-modules"],
            "README.md": ["setup-examples", "plugin-lists", "documented-modules"],
            **dict.fromkeys(("AGENTS.md", ".github/CONTRIBUTING.md", "doc/related_tools.md"),
                            ["documented-modules"]),
            "assets/overview.svg": ["plugin-lists"],
            "tools/dashboard-screenshots.py": ["dashboard-screenshots"],
        }
        self.assertEqual(set(own["queue"]["unread"]["paths"]), {"assets/", *checked})
        for path, lanes in checked.items():
            with self.subTest(path=path):
                self.assertEqual(mq.docs_lanes(own, [path]), [*always, *lanes])
                self.assertFalse(mq.carried_over(path, own, set()))
                # Beside code the gate runs those lanes' tests, so nothing waits for admission before it (#694).
                self.assertEqual(mq.lanes_of(own, [path, "src/python/queuekeeper/config.py"]), [*always, "gate"])
        self.assertEqual(run(ROOT, "git", "ls-files", "--", "guides"), "")
        for path in ("assets/dashboard-farm.png",):
            with self.subTest(path=path):
                self.assertTrue((ROOT / path).is_file())
                self.assertEqual(mq.docs_lanes(own, [path]), always)
                self.assertIsNone(mq.docs_lanes(own, [path, "src/python/queuekeeper/config.py"]))
                self.assertTrue(mq.carried_over(path, own, set()))
        old = "guides" + "/maintenance.md"   # the guide's path before the move, which no default takes
        for path in ("queuekeeper.json", "tests/core/test_docs.py", old, "doc/diagram.png"):
            with self.subTest(path=path):
                self.assertIsNone(mq.docs_lanes(own, [path]))
                self.assertFalse(mq.carried_over(path, own, set()))
        # Its implicit docs lane checks agent instructions that no other lane reads (#255).
        self.assertEqual(mq.docs_lanes(own, ["CLAUDE.md"]), always)
        self.assertTrue(mq.carried_over("CLAUDE.md", own, set()))

    def test_a_default_docs_file_moved_into_source_keeps_code_gate(self):
        self.commit("README.md", "guide", "# Guide\n")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        run(self.repo, "git", "checkout", "-q", "-B", "move", "origin/main")
        (self.repo / "src").mkdir()
        run(self.repo, "git", "mv", "README.md", "src/input.md")
        run(self.repo, "git", "commit", "-qm", "Move documentation to source")
        [identifier] = self.add("move")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertNotIn("docsOnly", self.state(identifier))
        self.assertEqual(self.gates(), 1)


class ImplicitDocsLane(Fixture):
    """`qk run docs` in a project with no docs lane runs the toolkit's docs check as a lane: offered to the other Mac
    and admitted like any other (owner's decision, 2026-11-09, historical issue 305). Queuekeeper has no spelling
    check, so spelling is a lane like any other, which a project has only when it configures one (vocaro/queuekeeper#69)."""
    OFFERED = SimpleNamespace(status=0)

    def eng_run(self, *words):
        return cli.main(["--project", str(self.repo), "run", *words])

    def test_it_is_offered_to_the_farm_mac_as_any_lane_is(self):
        with patch.object(cli.remote, "first", return_value=self.OFFERED) as first:
            self.assertEqual(self.eng_run("docs"), 0)
        config, lane = first.call_args.args[1:3]
        self.assertEqual(lane, "docs")
        self.assertEqual(config["lanes"]["docs"], {"command": configuration.IMPLICIT_DOCS,
                                                   "timeout": configuration.PREFLIGHT_LIMIT})
        self.assertIsNone(configuration.stays(config["lanes"], "docs"))

    def test_a_projects_own_spelling_lane_keeps_its_command(self):
        config = self.config()
        config["lanes"]["spelling"] = {"command": ["python3", "lane.py"]}
        self.publish(config, "Add a spelling lane")
        with patch.object(cli.remote, "first", return_value=self.OFFERED) as first:
            self.assertEqual(self.eng_run("spelling"), 0)
        self.assertEqual(first.call_args.args[1]["lanes"]["spelling"], {"command": ["python3", "lane.py"]})

    def test_it_waits_for_admission_and_no_admission_runs_nothing(self):
        with patch.object(cli, "refresh_policy", return_value="policy"), \
                patch.object(cli, "admitted_here", return_value=mq.resources.BUSY) as admitted, \
                patch.object(cli.processes, "run", side_effect=AssertionError("ran with no admission")):
            self.assertEqual(self.eng_run("--here", "docs"), mq.resources.BUSY)
        self.assertEqual(admitted.call_args.args[1:3], ("docs", "fixture docs"))

    def test_spelling_and_any_other_lane_a_project_lacks_are_refused(self):
        for name in ("spelling", "nonesuch"):
            with self.subTest(name=name), \
                    patch.object(cli.remote, "first", side_effect=AssertionError("offered a lane that does not exist")), \
                    contextlib.redirect_stderr(io.StringIO()) as said:
                self.assertEqual(self.eng_run(name), 2)
                self.assertIn(f"No configured lane: {name}", said.getvalue())

    def test_with_no_launcher_it_runs_with_the_toolkit_on_the_mac_that_runs_it(self):
        # On another Mac QUEUEKEEPER_ROOT names the toolkit sent there, and qk run there makes the command
        # (offload_host); a project needs no launcher for it (vocaro/queuekeeper#108).
        (self.repo / "scripts/qk").unlink()
        sent = self.base / "sent-toolkit"
        with patch.dict(os.environ, {"QUEUEKEEPER_ROOT": str(sent)}), \
                patch.object(cli.remote, "first", return_value=self.OFFERED) as first:
            self.assertEqual(self.eng_run("docs"), 0)
        config = first.call_args.args[1]
        self.assertEqual(config["lanes"]["docs"], {
            "command": [sys.executable, str(sent / "bin/qk"), "--project", str(self.repo), "docs", "check"],
            "timeout": configuration.PREFLIGHT_LIMIT})
        self.assertIsNone(configuration.stays(config["lanes"], "docs"))


class AheadOfTheQueue(Fixture):
    """qk land's emergency options --front and --no-gate, in every repository with no setting (owner's decision,
    2026-11-04, historical issue 163); --no-gate needs a written reason."""
    WHY = "a flaky voice test unrelated to the fix fails the gate"

    def setUp(self):
        super().setUp()
        self.light_counter, self.light_status = self.base / "light-runs", self.base / "light-status"
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["light"] = {"command": ["python3", "lane.py", str(self.light_counter), str(self.light_status)]}
        config["queue"]["preflight"] = ["light"]
        self.configured = config
        self.publish(config, "Add a preflight lane")
        self.counter.unlink(missing_ok=True)
        self.light_counter.unlink(missing_ok=True)

    def light(self):
        return len(self.light_counter.read_text()) if self.light_counter.exists() else 0

    def add_with(self, branch, **options):
        with patch.object(mq.Queue, "start"), patch("builtins.print"): return mq.add(self.repo, branch, **options)

    def ungated(self, branch):
        return self.add_with(branch, no_gate=True, why=self.WHY)

    def rounds(self, count=1):
        """count rounds of one worker, and what it said."""
        said, worker = [], mq.Worker(mq.Queue(self.repo))
        with patch.object(mq.Worker, "say", lambda _, words: said.append(words)):
            for _ in range(count): worker.round()
        return worker, said

    def tip_message(self):
        run(self.repo, "git", "fetch", "-q", "origin")
        return run(self.repo, "git", "log", "-1", "--format=%B", "origin/main")

    def queue_status(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out): mq.status(self.repo)
        return out.getvalue()

    def test_no_gate_needs_a_written_reason(self):
        self.commit("fix", "fix")
        for why in (None, "", "  "):
            with self.subTest(why=why), self.assertRaisesRegex(ValueError, "--no-gate needs a written reason"):
                self.add_with("fix", no_gate=True, why=why)
        with self.assertRaisesRegex(ValueError, "--why is the reason for --front or --no-gate"):
            self.add_with("fix", why=self.WHY)
        self.assertEqual(mq.Queue(self.repo).all(), [])
        # The control: with a reason it is queued, and the reason is kept on one line.
        identifier = self.add_with("fix", no_gate=True, why="a flaky test\n  fails the gate")
        self.assertEqual((self.state(identifier)["noGate"], self.state(identifier)["aheadWhy"]),
                         (True, "a flaky test fails the gate"))

    def test_both_options_work_with_no_setting_and_main_cannot_declare_one(self):
        # The fixture's main declares neither, and front needs no reason.
        self.commit("a", "a")
        identifier = self.add_with("a", front=True)
        self.assertEqual(self.state(identifier)["front"], True)
        self.assertNotIn("aheadWhy", self.state(identifier))
        for name in ("front", "noGate"):
            with self.subTest(name=name):
                (self.repo / "queuekeeper.json").write_text(json.dumps(
                    {**self.configured, "queue": {name: {"why": "a setting that no longer exists"}}}))
                with self.assertRaisesRegex(ValueError, "queue supports only"): self.config()
        schema = json.loads((ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())["properties"]["queue"]["properties"]
        self.assertFalse({"front", "noGate"} & set(schema))

    def test_a_front_entry_is_tested_next_as_a_batch_of_its_own(self):
        self.commit("a", "a"); self.commit("b", "b"); self.commit("c", "c")
        a, b = self.add("a", "b")
        c = self.add_with("c", front=True, why="an important toolkit fix")
        _, said = self.rounds()
        self.assertEqual([self.state(i)["state"] for i in (a, b, c)], ["queued", "queued", "landed"])
        self.assertEqual(self.gates(), 1)
        self.assertTrue(any("at the front of the queue" in words for words in said), said)
        self.assertNotIn("ungated", self.state(c))
        # Those already queued are tested with the fix, without being queued again.
        self.rounds()
        self.assertEqual([self.state(i)["state"] for i in (a, b)], ["landed"] * 2)
        self.assertEqual(self.gates(), 2)
        log = run(self.repo, "git", "log", "--format=%s", "origin/main").splitlines()
        self.assertEqual(log[:3], ["Add b", "Add a", "Add c"])

    def move(self, *words):
        """`qk queue front` with words, as (its exit status, what it said); no worker starts."""
        parser = argparse.ArgumentParser()
        mq.add_arguments(parser)
        said = io.StringIO()
        with patch.object(mq.Queue, "start") as start, contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            status = mq.main(self.repo, parser.parse_args(["front", *words]))
        self.assertEqual(start.called, status == 0)
        return status, said.getvalue()

    def test_an_entry_already_queued_moves_to_the_front_by_its_id(self):
        self.commit("a", "a"); self.commit("b", "b"); self.commit("c", "c")
        a, b, c = self.add("a", "b", "c")
        status, said = self.move(c, "--why", "an important  toolkit fix")
        self.assertEqual(status, 0)
        self.assertIn(f"{c} now is tested next, ahead of everything waiting", said)
        self.assertEqual((self.state(c)["front"], self.state(c)["aheadWhy"]), (True, "an important toolkit fix"))
        self.assertNotIn("noGate", self.state(c))
        # The status lists it where it will be tested, in words and in JSON, with the line that explains it.
        shown = self.queue_status()
        self.assertEqual(re.findall(r"^queued +(\S+)", shown, re.M), [c, a, b])
        self.assertIn("(--front), because an important toolkit fix", shown)
        self.assertEqual([entry["id"] for entry in mq.snapshot(self.repo)["waiting"]], [c, a, b])
        self.rounds()
        self.assertEqual([self.state(i)["state"] for i in (a, b, c)], ["queued", "queued", "landed"])
        self.assertEqual(self.gates(), 1)  # its full gate ran

    def test_moving_to_the_front_needs_no_reason_and_an_entry_that_waits(self):
        self.commit("a", "a")
        [a] = self.add("a")
        self.assertEqual(self.move(a)[0], 0)
        self.assertNotIn("aheadWhy", self.state(a))
        with self.assertRaisesRegex(ValueError, "The queue has no entry nothing"): self.move("nothing")
        for state, words in (("testing", "already testing"), ("passed", "already passed its gate"),
                             ("landed", r"settled \(landed\)"), ("failed", r"settled \(failed\).*land it again"),
                             ("removed", r"settled \(removed\)")):
            with self.subTest(state=state):
                before = {key: value for key, value in self.state(a).items() if key != "front"}
                mq.Queue(self.repo).save({**before, "state": state})
                status, said = self.move(a, "--why", "urgent")
                self.assertEqual(status, 1)
                self.assertRegex(said, words)
                self.assertEqual(self.state(a), {**before, "state": state})

    def test_an_alone_entry_is_not_moved_to_the_front(self):
        self.commit("a", "a")
        a = self.add_with("a", alone=True)
        status, said = self.move(a)
        self.assertEqual(status, 1)
        self.assertIn("queued with --alone", said)
        self.assertNotIn("front", self.state(a))

    def test_without_front_the_same_entries_share_one_gate_in_order(self):
        self.commit("a", "a"); self.commit("b", "b"); self.commit("c", "c")
        ids = self.add("a", "b", "c")
        self.rounds()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed"] * 3)
        self.assertEqual(self.gates(), 1)
        self.assertEqual(run(self.repo, "git", "log", "--format=%s", "origin/main").splitlines()[:3],
                         ["Add c", "Add b", "Add a"])

    def test_front_again_moves_an_entry_already_queued(self):
        self.commit("a", "a"); self.commit("b", "b")
        a, b = self.add("a", "b")
        self.assertEqual(self.add_with("b", front=True, why="it unblocks the queue"), b)
        described = mq.describe(self.state(b))
        self.assertIn("is tested next", described)
        self.assertIn("because it unblocks the queue", described)
        self.rounds()
        self.assertEqual([self.state(i)["state"] for i in (a, b)], ["queued", "landed"])

    def test_a_front_entry_leaves_a_bisect_where_it_was(self):
        self.commit("a", "a"); self.commit("bad", "bad")
        self.add("a")
        identifier = self.add_with("bad", front=True)
        worker = mq.Worker(mq.Queue(self.repo))
        worker.limit, worker.suspects = 1, 2
        with patch.object(mq.Worker, "say"): worker.round()
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertEqual((worker.limit, worker.suspects), (1, 2))

    def test_no_gate_lands_on_the_light_lanes_and_records_its_reason(self):
        tip = self.commit("fix", "fix")
        identifier = self.ungated("fix")
        _, said = self.rounds()
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "landed")
        self.assertEqual((self.gates(), self.light()), (0, 1))
        self.assertEqual(entry["ungated"], {"why": self.WHY, "lanes": ["light"]})
        self.assertNotIn("gatedOn", entry)
        self.assertTrue(any("lands without the gate" in words and self.WHY in words
                            and "the next gate on main covers it" in words for words in said), said)
        # Main's history says so, with the reason, and the commit keeps its message, author and tree.
        message = self.tip_message()
        self.assertTrue(message.startswith("Add fix"), message)
        self.assertIn(f"{mq.UNGATED}: qk land --no-gate ran light", message)
        self.assertIn(f"because {self.WHY}", message)
        self.assertEqual(run(self.repo, "git", "log", "-1", "--format=%an %T", "origin/main"),
                         run(self.repo, "git", "log", "-1", "--format=%an %T", tip))
        self.assertIn(f"landed without the gate, on light, because {self.WHY}", mq.describe(entry))
        # The UNGATED amend keeps the author, date and subject by which the entry finds its own commit (#184).
        self.assertEqual(entry["landedAs"], run(self.repo, "git", "rev-parse", "origin/main"))
        self.assertEqual(entry["landedCommits"], 1)
        self.assertIn(f"ungated on main: {identifier}", self.queue_status())
        # A later gate on main covers it, and the status says no more of it.
        self.commit("later", "later")
        later = self.add_with("later")
        self.rounds()
        self.assertEqual(self.state(later)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        self.assertNotIn(mq.UNGATED, self.tip_message())
        self.assertNotIn("ungated on main", self.queue_status())

    def test_a_project_with_no_preflight_lanes_lands_ungated_on_none(self):
        # A lane named spelling is no preflight lane unless queue.preflight lists it (vocaro/queuekeeper#69).
        config = json.loads(json.dumps(self.configured))
        config["lanes"]["spelling"] = config["lanes"].pop("light")
        del config["queue"]["preflight"]
        run(self.repo, "git", "checkout", "-q", "--detach", "origin/main")
        self.publish(config, "No preflight lane")
        self.counter.unlink(missing_ok=True)
        self.commit("fix", "fix")
        identifier = self.ungated("fix")
        _, said = self.rounds()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((self.gates(), self.light()), (0, 0))
        self.assertEqual(self.state(identifier)["ungated"]["lanes"], [])
        self.assertTrue(any("running only no lane; the next gate on main covers it" in words for words in said), said)

    def test_an_ungated_landing_fails_on_its_preflight_lane(self):
        # The fixture's lane fails on a tree holding a file named bad.
        self.commit("bad", "bad")
        identifier = self.ungated("bad")
        self.rounds()
        self.assertEqual(self.state(identifier)["state"], "failed")
        # Once on the entry, and once more on origin/main alone, which passes it (#180).
        self.assertEqual((self.gates(), self.light()), (0, 2))
        self.assertNotIn("bad", self.main_files())

    def test_a_docs_only_landing_does_not_cover_an_ungated_one(self):
        config = json.loads(json.dumps(self.configured))
        config["queue"]["unread"] = {"paths": {"doc/": "no code lane reads it"}, "lanes": ["light"], "defaults": False}
        run(self.repo, "git", "checkout", "-q", "--detach", "origin/main")
        self.publish(config, "Declare the docs")
        self.commit("fix", "fix")
        identifier = self.ungated("fix")
        self.rounds()
        self.commit("doc/guide.md", "guide")
        self.add("guide")
        self.rounds()
        self.assertEqual(self.gates(), 0)
        self.assertIn(f"ungated on main: {identifier}", self.queue_status())

    def test_an_ungated_entry_waits_its_turn_and_lands_alone(self):
        self.commit("a", "a"); self.commit("b", "b"); self.commit("c", "c")
        [a] = self.add("a")
        b = self.ungated("b")
        [c] = self.add("c")
        self.rounds()
        self.assertEqual([self.state(i)["state"] for i in (a, b, c)], ["landed", "queued", "queued"])
        self.assertEqual(self.gates(), 1)
        self.rounds()
        self.assertEqual([self.state(i)["state"] for i in (b, c)], ["landed", "queued"])
        self.assertEqual(self.gates(), 1)
        self.assertIn("ungated", self.state(b))
        self.rounds()
        self.assertEqual(self.state(c)["state"], "landed")
        self.assertEqual(self.gates(), 2)

    def test_alone_waits_for_older_entries_and_has_a_gate_of_its_own(self):
        self.commit("older", "older")
        self.commit("wide", "wide")
        self.commit("later", "later")
        older = self.add_with("older")
        # Exercise the land command's option in addition to the queue worker.
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()), patch.object(cli.plugins, "recover"), \
                contextlib.chdir(self.repo):
            self.assertEqual(cli.main(["--project", str(self.repo), "land", "wide", "--alone"]), 0)
        wide = next(e["id"] for e in mq.Queue(self.repo).waiting() if e["branch"] == "wide")
        later = self.add_with("later")
        self.rounds()
        self.assertEqual([self.state(i)["state"] for i in (older, wide, later)], ["landed", "queued", "queued"])
        self.rounds()
        self.assertEqual([self.state(i)["state"] for i in (wide, later)], ["landed", "queued"])
        self.assertEqual(self.gates(), 2)
        self.assertIn("gatedOn", self.state(wide))
        self.rounds()
        self.assertEqual(self.state(later)["state"], "landed")
        self.assertEqual(self.gates(), 3)

    def test_a_move_holds_both_paths_until_the_entry_is_removed(self):
        self.commit("old.txt", "setup")
        run(self.repo, "git", "push", "-q", "origin", "setup:main")
        run(self.repo, "git", "checkout", "-q", "-b", "move", "origin/main")
        run(self.repo, "git", "mv", "old.txt", "new.txt")
        run(self.repo, "git", "commit", "-qm", "Move the specimen")
        move = self.add_with("move", alone=True)
        self.assertEqual(self.state(move)["reservedPaths"], ["new.txt", "old.txt"])
        for branch, name in (("old", "old.txt"), ("new", "new.txt")):
            with self.subTest(name=name):
                self.commit(name, branch, content="later contents")
                with self.assertRaises(mq.Refused) as caught:
                    self.add_with(branch)
                self.assertEqual(caught.exception.waits_for, [move])
                self.assertIn(name, str(caught.exception))
        queue = mq.Queue(self.repo)
        self.assertEqual([entry["id"] for entry in queue.waiting()], [move])
        mq.remove(queue, move, quiet=True)
        self.assertEqual(self.state(move)["state"], mq.REMOVED)
        self.assertEqual(self.state(self.add_with("old"))["state"], mq.QUEUED)

    def test_a_reservation_arriving_during_preflight_does_not_replace_an_earlier_entry(self):
        self.commit("path.txt", "ordinary", content="older")
        self.commit("path.txt", "move", content="holder")
        earlier = self.add_with("ordinary")
        original = self.state(earlier)
        self.commit("path.txt", "ordinary", content="newer")
        real = mq.preflight_before_queued

        def before(*args):
            with patch.object(mq, "preflight_before_queued", side_effect=real):
                holder.append(self.add_with("move", alone=True))
            return real(*args)

        holder = []
        with patch.object(mq, "preflight_before_queued", side_effect=before), self.assertRaises(mq.Refused) as caught:
            self.add_with("ordinary")
        self.assertEqual(caught.exception.waits_for, holder)
        self.assertIn("holds path.txt with --alone", str(caught.exception))
        self.assertEqual(self.state(earlier), original)
        self.assertEqual([e["id"] for e in mq.Queue(self.repo).waiting()], [earlier, *holder])
        self.rounds(2)
        # An older entry can still create a real conflict; the terminal send-back releases the protection.
        self.assertEqual(self.state(earlier)["state"], mq.LANDED)
        self.assertEqual(self.state(holder[0])["state"], mq.CONFLICT)
        self.commit("path.txt", "ordinary", content="rebased")
        self.assertEqual(self.state(self.add_with("ordinary"))["state"], mq.QUEUED)

    def test_a_replacement_whose_entry_cannot_be_saved_restores_the_old_entry(self):
        self.commit("path.txt", "will-replace", content="old")
        earlier = self.add_with("will-replace")
        original = self.state(earlier)
        refs = run(self.repo, "git", "for-each-ref", "refs/queuekeeper/queue")
        newer = self.commit("path.txt", "will-replace", content="new")
        real = mq.Queue.save

        def save(queue, entry):
            if entry["tip"] == newer:
                raise OSError("cannot write the new entry")
            return real(queue, entry)

        with patch.object(mq.Queue, "save", autospec=True, side_effect=save), \
                self.assertRaisesRegex(OSError, "cannot write the new entry"):
            self.add_with("will-replace", alone=True)
        self.assertEqual(self.state(earlier), original)
        self.assertEqual(run(self.repo, "git", "for-each-ref", "refs/queuekeeper/queue"), refs)
        self.assertEqual([entry["id"] for entry in mq.Queue(self.repo).all()], [earlier])

    def test_front_and_no_gate_together_land_at_once(self):
        self.commit("a", "a"); self.commit("fix", "fix")
        [a] = self.add("a")
        fix = self.add_with("fix", front=True, no_gate=True, why=self.WHY)
        self.rounds()
        self.assertEqual([self.state(i)["state"] for i in (a, fix)], ["queued", "landed"])
        self.assertEqual((self.gates(), self.light()), (0, 1))
        self.assertIn(mq.UNGATED, self.tip_message())

    def test_front_and_no_gate_together_go_ahead_of_an_older_front_entry(self):
        """The ungated entry needs no gate, so it does not wait for one an older --front entry runs
        (vocaro/queuekeeper#26)."""
        self.commit("first", "first"); self.commit("fix", "fix")
        first = self.add_with("first", front=True)
        fix = self.add_with("fix", front=True, no_gate=True, why=self.WHY)
        self.rounds()
        self.assertEqual([self.state(i)["state"] for i in (first, fix)], ["queued", "landed"])
        self.assertEqual(self.gates(), 0)
        self.rounds()
        self.assertEqual(self.state(first)["state"], "landed")

    def test_a_light_lane_that_fails_sends_it_back(self):
        self.light_status.write_text("1")
        self.commit("fix", "fix")
        identifier = self.ungated("fix")
        self.rounds()
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertNotIn("fix", self.main_files())

    def test_the_pre_push_hook_still_runs_and_its_refusal_sends_back(self):
        self.ran = self.base / "hook-runs"
        PrePushHooks.hook(self, "exit 1")
        self.commit("fix", "fix")
        identifier = self.ungated("fix")
        with contextlib.redirect_stdout(io.StringIO()): self.work()
        self.assertEqual(len(PrePushHooks.runs(self)), 1)
        self.assertIn("pre-push hook refused", self.state(identifier)["why"])
        self.assertNotIn("fix", self.main_files())
        self.assertEqual(self.state(identifier)["state"], "failed")

    def test_the_options_reach_eng_land_and_eng_queue_add(self):
        import argparse
        for adder, words in ((mq.land_arguments, []), (mq.add_arguments, ["add"])):
            parser = argparse.ArgumentParser()
            adder(parser)
            asked = parser.parse_args([*words, "--front", "--no-gate", "--why", "a reason"])
            plain = parser.parse_args(words)
            self.assertEqual((asked.front, asked.no_gate, asked.why, plain.front, plain.no_gate, plain.why),
                             (True, True, "a reason", False, False, None))


class FunctionMapGates(Fixture):
    """A gate narrowed to the test classes a function map chose lands as a partial gate (vocaro/queuekeeper#378)."""
    CHOICE = {"names": ["unit.test_a.A"], "selected": 1, "total": 4, "map": "abcdef123456", "behind": 3,
              "left": "none of the other classes entered a function the batch changes", "why": {"unit.test_a.A": "x"}}

    def narrowing(self, choice):
        return patch.object(mq.Worker, "narrow", lambda worker, base, head, lanes, changed: choice and {"gate": choice})

    def test_the_gate_runs_only_the_chosen_names_and_the_landing_records_the_selection(self):
        # The fixture's lane reads its counter and status from its first two arguments when it has any, and ignores the rest.
        config = self.config()
        config["lanes"]["gate"]["command"] = ["python3", "lane.py", str(self.counter), str(self.base / "status")]
        self.publish(config, "Give the gate lane its arguments")
        self.commit("a", "a")
        [identifier] = self.add("a")
        seen = []
        real = mq.Worker.gate
        def gate(worker, lanes, round_name, **options):
            seen.append(options.get("narrowed"))
            return real(worker, lanes, round_name, **options)
        with self.narrowing(self.CHOICE), patch.object(mq.Worker, "gate", gate): self.work()
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "landed", entry.get("why"))
        self.assertEqual(seen, [{"gate": self.CHOICE}])
        tests = entry["partialGate"]["tests"]["gate"]
        self.assertEqual((tests["selected"], tests["total"], tests["map"], tests["behind"]),
                         (1, 4, "abcdef123456", 3))
        self.assertIn("none of the other classes", tests["left"])
        self.assertEqual(agent_results.entry_result(mq.Queue(self.repo), self.state(identifier))["testSelection"]["gate"]["selected"], 1)
        self.assertIn("the gate lane ran 1 of 4 test classes", mq.partial_said(entry["partialGate"]))

    def test_the_gate_gives_the_lane_the_selections_arguments(self):
        """They hold --require-imports beside the names (vocaro/queuekeeper#730)."""
        given = self.base / "given"
        config = self.config()
        config["lanes"]["gate"]["command"] = ["python3", "-c", "import sys; open(sys.argv[1], 'w').write(' '.join(sys.argv[2:]))",
                                              str(given)]
        self.publish(config, "Have the gate lane keep its arguments")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.narrowing({**self.CHOICE, "arguments": ["unit.test_a.A", "--require-imports"]}): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed", self.state(identifier).get("why"))
        self.assertEqual(given.read_text(), "unit.test_a.A --require-imports")

    def test_a_gate_the_map_cannot_narrow_lands_whole_with_no_partial_gate(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.narrowing(None): self.work()
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "landed")
        self.assertNotIn("partialGate", entry)

    def test_an_entry_s_record_and_result_say_why_its_gate_ran_whole(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        def narrow(worker, base, head, lanes, changed):
            worker.ran_whole = {"gate": "the changes reach every class, most of them by a.py"}
            return {}
        with patch.object(mq.Worker, "narrow", narrow): self.work()
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "landed", entry.get("why"))
        said = {"gate": "the changes reach every class, most of them by a.py"}
        self.assertEqual(agent_results.entry_result(mq.Queue(self.repo), entry)["wholeGate"], said)
        said_as_text = io.StringIO()
        with contextlib.redirect_stdout(said_as_text): agent_results.result(self.repo, identifier)
        self.assertIn("gate ran whole, not by a function map: the changes reach every class", said_as_text.getvalue())
        self.assertNotIn("ran whole", mq.describe(entry))  # qk queue status keeps its lines short

    def test_a_lane_that_does_not_set_testMap_is_never_narrowed(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        said = []
        with patch.object(mq.Worker, "say", lambda worker, line, *rest, **more: said.append(line)): self.work()
        self.assertNotIn("partialGate", self.state(identifier))
        self.assertFalse([line for line in said if "function map" in line])

    def test_a_lane_a_plugin_s_recorder_records_is_narrowed_and_its_words_go_to_the_lane(self):
        # vocaro/queuekeeper#491: the lane is no qk unittest lane, so the recorder's map chooses, and the words it gives
        # the lane after `--` are what run, not the class names.
        class Records(mq.plugins.Recorder):
            def records(self, lane): return "xctest" in lane["command"]
        main = {"lanes": {"gate": {"command": ["qk", "apple", "xctest"], "testMap": True},
                          "other": {"command": ["make", "test"], "testMap": True}}}
        chose = {**self.CHOICE, "arguments": ["--skip-class", "M.B"]}
        said = []
        worker = SimpleNamespace(queue=SimpleNamespace(main_checkout="/main"), checkout="/checkout", say=said.append)
        with patch.object(mq, "config_at", return_value=main), patch.object(mq.plugins, "TEST_RECORDERS", [Records()]), \
                patch.object(mq.function_map, "choose_recorded", return_value=chose) as chosen:
            found = mq.Worker.narrow(worker, "base", "head", ["gate", "other"], [])
        self.assertEqual(found, {"gate": chose})
        self.assertIsInstance(chosen.call_args.args[3], Records)

    def test_a_narrowed_gate_always_runs_the_tests_of_the_docs_lanes_it_holds(self):
        # vocaro/queuekeeper#694: the map leaves out what reads a path queue.unread takes.
        def suite(*words): return {"command": ["python3", "scripts/qk", "unittest", "-s", "tests", *words]}
        main = {"lanes": {"gate": {**suite(), "testMap": True}, "lists": suite("core.test_lists")},
                "queue": {"unread": {"paths": {"doc/": {"why": "only lists reads it", "lanes": ["lists"]}}}}}
        worker = SimpleNamespace(queue=SimpleNamespace(main_checkout="/main"), checkout="/checkout", say=self.fail)
        for changed, always in ((["doc/a.md", "src/a.py"], ["core.test_lists"]), (["src/a.py"], [])):
            with self.subTest(changed=changed), patch.object(mq, "config_at", return_value=main), \
                    patch.object(mq.isolation, "working_tree", return_value={}), \
                    patch.object(mq.Worker, "isolation_for", return_value={}), \
                    patch.object(mq.function_map, "choose", return_value=self.CHOICE) as chosen:
                self.assertEqual(mq.Worker.narrow(worker, "base", "head", ["docs", "gate"], changed), {"gate": self.CHOICE})
                self.assertEqual(list(chosen.call_args.kwargs["always"]), always)

    def test_a_recorded_lane_whose_map_cannot_say_runs_whole_and_says_why(self):
        class Records(mq.plugins.Recorder):
            def records(self, lane): return True
        main = {"lanes": {"gate": {"command": ["qk", "apple", "xctest"], "testMap": True}}}
        said = []
        worker = SimpleNamespace(queue=SimpleNamespace(main_checkout="/main"), checkout="/checkout", say=said.append)
        with patch.object(mq, "config_at", return_value=main), patch.object(mq.plugins, "TEST_RECORDERS", [Records()]), \
                patch.object(mq.function_map, "choose_recorded", side_effect=mq.function_map.Whole("no map")):
            self.assertEqual(mq.Worker.narrow(worker, "base", "head", ["gate"], []), {})
        self.assertEqual(said, ["gate: runs whole, not by a function map: no map"])


if __name__ == "__main__":
    unittest.main()

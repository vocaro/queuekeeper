"""The merge queue against real Git repositories: a round that uses the lanes that passed in the round before it, when
another lane of that round gave no verdict (vocaro/queuekeeper#671)."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper import agent_results, cli, events, gate_reuse, lane_timing, merge_queue as mq, offload_host
import host_isolation  # noqa: F401

from test_support.queue import Fixture, run

USES = ()
shard_by = "class"


# A lane that runs the tests its tree's suite.py defines, and says how many.
COUNTING = """import pathlib
count = pathlib.Path("suite.py").read_text().count("def test")
print(f"Ran {count} tests in 0.001s\\n\\nOK")
"""


def suite(tests):
    return "".join(f"def test_{number}(): pass\n" for number in range(tests))


# A lane that ends each run as the next word of the file plan says, and passes once none is left: `crash` and `fault`
# are what ENDINGS, a platform's plugin, reports, `voided` fails after qk unittest's tests all passed, and a number is
# the exit status.
PLANNED = """import os, pathlib, sys
with open(sys.argv[-2], "a") as counter: counter.write("x")
print("queuekeeper unittest: 2 tests (0 skipped) in 1 processes, 1 at a time, 0.1s: OK", flush=True)
plan = pathlib.Path(sys.argv[-1])
word, *left = plan.read_text().split() or ["0"]
plan.write_text(" ".join(left))
if word == "crash": print("systemui died")
if word == "fault": (pathlib.Path(os.environ["QUEUEKEEPER_RESULTS_DIR"]) / "mount-fault").touch()
sys.exit(int(word) if word.isdigit() else 1)
"""


ENDINGS = """from pathlib import Path
from queuekeeper import plugins


def crash(results, log, began, ended):
    if "systemui died" not in log: return None
    return {"words": "systemui crashed", "process": "systemui", "device": "emulator-5554", "deviceKind": "emulator",
            "report": "tombstone", "captured": began, "tests": []}


def fault(results):
    return plugins.HostFault("a stale mount", plugins.HOST_BUILD_CACHE) if (Path(results) / "mount-fault").exists() else None


def register():
    if crash not in plugins.SYSTEM_CRASHES: plugins.SYSTEM_CRASHES.append(crash)
    if fault not in plugins.HOST_FAULTS: plugins.HOST_FAULTS.append(fault)
"""


class Stopped(Exception):
    """A worker that ends between two rounds."""


class Rounds(Fixture):
    """Two gate lanes, `gate` and then `integration`, each counting its runs. integration exits with what the file
    integration-status holds, and both may be reused: only its own missing verdict makes integration run again."""

    def setUp(self):
        super().setUp()
        (self.repo / ".git/info/exclude").write_text(".build/\n")
        self.inputs = self.base / "gate-inputs"
        self.inputs.write_text("toolchain 1")
        self.others, self.verdict = self.base / "integration-runs", self.base / "integration-status"
        self.settings = self.config()
        self.settings["lanes"]["integration"] = {
            "command": ["python3", "lane.py", str(self.others), str(self.verdict)]}
        probe = ["/bin/cat", str(self.inputs)]
        self.settings["queue"].update(lanes=["gate", "integration"], reuseGate={"gate": probe, "integration": probe})
        self.publish(self.settings)
        self.verdict.write_text("3")
        # Each round's commits get another time, so that the same changes on the same main are commits of other IDs.
        real, made = mq.Worker.integrate, []
        def integrate(worker, *arguments, **options):
            made.append(None)
            with patch.dict(os.environ, {"GIT_COMMITTER_DATE": f"2025-01-02T00:00:{len(made):02d}+0000"}):
                return real(worker, *arguments, **options)
        self.enterContext(patch.object(mq.Worker, "integrate", integrate))

    def runs(self):
        """How many times each lane ran: (gate, integration)."""
        return self.gates(), len(self.others.read_text()) if self.others.exists() else 0

    def queue(self):
        return mq.Queue(self.repo)

    def passes(self):
        return self.queue().round_passes()

    def rounds(self, *between):
        """Work the queue, calling each of between after the round of its number gave no verdict, before the worker
        starts the next; the last then lets integration pass. Returns what the worker said."""
        steps = list(between)
        def settled(worker, what, **_options):
            step = steps.pop(0) if steps else None
            if not steps: self.verdict.unlink(missing_ok=True)
            if step: step()
        with patch.object(mq.Worker, "settle", settled), contextlib.redirect_stdout(io.StringIO()) as said:
            self.work()
        return said.getvalue()

    def stop_after_one(self):
        """One round of the entries queued, whose worker ends before the next."""
        def stop(): raise Stopped
        with self.assertRaises(Stopped): self.rounds(stop)
        self.verdict.unlink(missing_ok=True)

    def submit(self, name="feature"):
        self.commit(name, name)
        return self.add(name)[0]

    def landed(self, identifier):
        state = self.state(identifier)
        self.assertEqual(state["state"], mq.LANDED, state)
        return state


class NextRound(Rounds):
    def test_only_the_unmeasured_lane_runs_again_and_the_entries_land(self):
        first, second = self.submit("one"), self.submit("two")
        seen = []
        real = mq.Worker.push
        def push(worker, *arguments, **options):
            seen.append("\n".join(mq.round_lines(worker.queue.round_state())))
            return real(worker, *arguments, **options)
        with patch.object(mq.Worker, "push", push):
            said = self.rounds(lambda: seen.append(self.passes()))
        self.assertEqual(self.runs(), (1, 2), said)
        left, status = seen
        source = left["lanes"]["gate"]
        self.assertEqual(list(left["lanes"]), ["gate"])
        began = [event for event in events.read(self.queue().directory) if event["kind"] == "round.began"]
        self.assertEqual(source["round"], began[0]["round"])
        self.assertNotEqual(began[0]["head"], began[1]["head"])
        self.assertEqual([run(self.repo, "git", "rev-parse", f"{event['head']}^{{tree}}") for event in began][0],
                         run(self.repo, "git", "rev-parse", f"{began[1]['head']}^{{tree}}"))
        words = f"gate: reused the pass of round {source['round']} at {began[0]['head'][:12]}"
        self.assertIn(words, said)
        self.assertIn(words, status)
        for identifier in (first, second):
            state = self.landed(identifier)
            self.assertEqual(state["reusedGates"], {"gate": source})
            self.assertEqual(agent_results.entry_result(self.queue(), state)["reusedGates"], {"gate": source})
            self.assertNotIn("gate", state.get("gateExecution") or {})
        with contextlib.redirect_stdout(io.StringIO()) as shown: agent_results.result(self.repo, first)
        self.assertIn(words, shown.getvalue())
        # The reuse is no run: its event has no seconds.
        ended = [event for event in events.read(self.queue().directory)
                 if event["kind"] == "gate.ended" and event["lane"] == "gate"]
        self.assertEqual([event.get("reused") for event in ended], [None, source])
        self.assertNotIn("seconds", ended[1])
        self.assertIn(f"reusing round {source['round']}'s run", events.words(ended[1]))
        # Only its counts are kept at the landed commit, naming the run they come from.
        store = mq.remote.store(self.repo) / began[1]["head"]
        self.assertFalse((store / "gate.json").exists())
        self.assertEqual(json.loads((store / "reused/gate.json").read_text())["reusedFrom"], source)
        self.assertEqual(Path(ended[1]["log"]).read_text(), words + "\n")
        self.assertIsNone(self.passes())

    def counting(self, gate=None):
        """Make gate, or its member of that name, run the tests that main's suite.py defines, two at first."""
        lane = {"command": ["python3", "-c", COUNTING]}
        self.settings["lanes"].update({"gate": lane} if gate is None else {gate: lane, "gate": {"parallel": [gate]}})
        (self.repo / "suite.py").write_text(suite(2))
        run(self.repo, "git", "add", "suite.py")
        self.publish(self.settings)

    def change(self, name, tests):
        self.commit("suite.py", name, suite(tests))
        return self.add(name)[0]

    def baseline(self, commit, lane="gate", group=None):
        return cli.count_history.baseline(self.repo, mq.remote.store(self.repo), lane, offload_host.mac_name(), commit,
                                          mq.remote.HERE, group=group)

    def test_a_change_that_drops_a_test_a_reused_landing_added_is_sent_back(self):
        self.counting()
        state = self.landed_by_reuse(self.change("more", 3))
        found = self.baseline(state["landedAs"])
        self.assertEqual((found.commit, found.executed), (state["landedAs"], 3))
        self.assertEqual(json.loads(Path(found.path).read_text())["reusedFrom"], state["reusedGates"]["gate"])
        fewer = self.change("fewer", 2)
        said = self.rounds()
        self.assertEqual(self.state(fewer)["state"], mq.FAILED, said)
        logs = "".join(path.read_text(errors="replace") for path in self.queue().logs.glob("*-gate.log"))
        self.assertIn("gate executed 2 tests, 1 fewer than the 3", logs)

    def test_a_reused_group_holds_later_runs_to_its_members_counts(self):
        self.counting("member")
        state = self.landed_by_reuse(self.change("more", 3))
        found = self.baseline(state["landedAs"], "member", "gate")
        self.assertEqual((found.commit, found.executed), (state["landedAs"], 3))
        fewer = self.change("fewer", 2)
        said = self.rounds()
        self.assertEqual(self.state(fewer)["state"], mq.FAILED, said)

    def landed_by_reuse(self, identifier):
        self.rounds(None)
        state = self.landed(identifier)
        self.assertEqual(list(state["reusedGates"]), ["gate"])
        return state

    def test_the_counts_kept_for_a_reuse_are_no_pass_no_timing_and_no_flake(self):
        def timings(): return [entry for entry in lane_timing.read() if entry.get("lane") == "gate"]
        before, ran = len(timings()), []
        identifier = self.submit()
        self.rounds(lambda: ran.append(len(timings())))
        state = self.landed(identifier)
        self.assertEqual(ran, [before + 1])
        self.assertEqual(len(timings()), before + 1)
        self.assertFalse(state.get("flakes"))
        self.assertEqual(self.tracked, [])
        landed, checkout = state["landedAs"], self.queue().checkout
        path = mq.remote.store(self.repo) / landed / "reused/gate.json"
        copy = json.loads(path.read_text())
        self.assertIsNone(mq.remote.passed(self.repo, "gate", landed))
        self.assertIsNone(gate_reuse.lane_pass(checkout, "gate", landed, path.parent, "round", self.base / "log"))
        # Nor by a source that names the copy, for the next round or as a local pass of a submitted commit.
        named = {**state["reusedGates"]["gate"], "commit": landed, "receipt": gate_reuse.digest(copy)}
        environment, toolkit = mq.environment(), os.environ["QUEUEKEEPER_ROOT"]
        def next_round(source):
            return gate_reuse.from_round(checkout, self.settings, "gate", source, landed, toolkit, environment,
                                         environment, gate_reuse.conditions(environment))
        self.assertEqual(next_round(state["reusedGates"]["gate"]), state["reusedGates"]["gate"])
        self.assertIsNone(next_round(named))
        self.assertIsNone(gate_reuse.reusable(checkout, self.settings, "gate", [{"gateCandidates": {"gate": named}}],
                                              landed, toolkit, environment))

    def test_a_worker_started_between_the_rounds_reuses_the_pass(self):
        identifier = self.submit()
        self.stop_after_one()
        self.assertEqual(self.runs(), (1, 1))
        said = self.rounds()
        self.assertEqual(self.runs(), (1, 2), said)
        self.assertIn("gate", self.landed(identifier)["reusedGates"])

    def test_a_third_round_names_the_run_itself_and_its_age_counts_from_it(self):
        identifier = self.submit()
        left = []
        self.rounds(lambda: left.append(self.passes()["lanes"]), lambda: left.append(self.passes()["lanes"]))
        self.assertEqual(self.runs(), (1, 3))
        self.assertEqual(left[0], left[1])
        self.assertEqual(self.landed(identifier)["reusedGates"], left[0])

    def test_a_lane_no_mac_admitted_leaves_the_others_passes(self):
        self.verdict.write_text("75")
        identifier = self.submit()
        self.rounds(None)
        self.assertEqual(self.runs(), (1, 2))
        self.landed(identifier)

    def test_a_project_that_does_not_opt_in_runs_every_lane(self):
        self.settings["queue"].pop("reuseGate")
        self.publish(self.settings)
        identifier = self.submit()
        self.rounds(lambda: self.assertIsNone(self.passes()))
        self.assertEqual(self.runs(), (2, 2))
        self.landed(identifier)

    def test_only_the_lanes_named_are_reused(self):
        self.settings["queue"]["reuseGate"].pop("gate")
        self.publish(self.settings)
        identifier = self.submit()
        self.rounds(lambda: self.assertIsNone(self.passes()))
        self.assertEqual(self.runs(), (2, 2))
        self.landed(identifier)

    def test_a_reused_lane_does_not_cover_the_pre_push_hook(self):
        self.settings["queue"]["hookCoveredBy"] = {"gate": "all of it"}
        self.publish(self.settings)
        identifier = self.submit()
        with patch.object(mq.Worker, "pre_push", return_value=(0, None)) as hook: self.rounds(None)
        self.assertIn("gate", self.landed(identifier)["reusedGates"])
        hook.assert_called_once()


class RunsAgain(Rounds):
    """What makes every lane of the next round run: each test changes one thing between the two rounds."""

    def refused(self, between, why=None):
        identifier = self.submit()
        def step():
            self.assertIn("gate", self.passes()["lanes"])  # it would be reused but for what between changes
            between()
        said = self.rounds(step)
        self.assertEqual(self.runs(), (2, 2), said)
        self.assertNotIn("reusedGates", {key: value for key, value in self.landed(identifier).items() if value})
        if why: self.assertIn(why, said)
        return said

    def rewrite(self, change):
        path = self.queue().passes_file
        record = json.loads(path.read_text())
        change(record)
        path.write_text(json.dumps(record))

    def advance_main(self, *words):
        run(self.repo, "git", "checkout", "-q", "-B", "ahead", "origin/main")
        run(self.repo, "git", "commit", "-q", "--allow-empty", "-m", "Another landing")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def test_another_base_with_the_same_tree(self):
        self.refused(self.advance_main, "main has moved")

    def test_another_batch(self):
        identifier = self.submit()
        self.stop_after_one()
        later = self.submit("later")
        said = self.rounds()
        self.assertEqual(self.runs(), (2, 2), said)
        self.assertIn("the batch differs", said)
        for each in (identifier, later): self.landed(each)

    def test_other_commits_of_the_same_entries(self):
        self.refused(lambda: self.rewrite(lambda record: record.update(commits="another")), "the commits tested differ")

    def test_changed_inputs(self):
        self.refused(lambda: self.inputs.write_text("toolchain 2"), "could not be verified")

    def test_inputs_that_cannot_be_read(self):
        self.refused(self.inputs.unlink, "could not be verified")

    def test_a_changed_environment(self):
        self.enterContext(patch.dict(os.environ, {"FIXTURE_SETTING": "1"}))
        self.refused(lambda: os.environ.update(FIXTURE_SETTING="2"), "the lanes' environment differs")

    def test_another_toolchain(self):
        self.refused(lambda: self.enterContext(patch.object(mq.plugins, "selected_location", return_value="/another")),
                     "its toolchain")

    def test_a_toolchain_that_cannot_be_read(self):
        unread = [{"expected": {"xcode": None}}]
        self.refused(lambda: self.enterContext(patch.object(mq.plugins, "dispatch_matches", return_value=unread)),
                     "could not be read")

    def test_a_record_that_cannot_be_read(self):
        self.refused(lambda: self.queue().passes_file.write_text("{"))

    def test_a_record_of_another_version(self):
        self.refused(lambda: self.rewrite(lambda record: record.update(version=0)))

    def test_a_pass_past_the_limit(self):
        def older(record): record["lanes"]["gate"]["at"] -= gate_reuse.ROUND_LIMIT + 60
        self.refused(lambda: self.rewrite(older), "could not be verified")

    def test_a_pass_from_the_future(self):
        def newer(record): record["lanes"]["gate"]["at"] += 3600
        self.refused(lambda: self.rewrite(newer), "could not be verified")

    def test_a_log_that_is_gone(self):
        self.refused(lambda: Path(self.passes()["lanes"]["gate"]["log"]).unlink(), "could not be verified")

    def test_a_receipt_that_is_gone(self):
        def remove():
            (mq.remote.store(self.repo) / self.passes()["lanes"]["gate"]["commit"] / "gate.json").unlink()
        self.refused(remove, "could not be verified")

    def test_a_round_between_them(self):
        """Another batch's lanes may have built in the checkout what an unmeasured lane reads."""
        identifier = self.submit()
        self.stop_after_one()
        self.verdict.write_text("1")
        front = self.submit("front")
        queue = self.queue()
        queue.record({"id": front}, front=True)
        real = mq.Queue.settle
        def settle(worker, entry, state, **fields):
            self.verdict.unlink(missing_ok=True)
            return real(worker, entry, state, **fields)
        with patch.object(mq.Queue, "settle", settle): self.rounds()
        self.assertEqual(self.state(front)["state"], mq.FAILED)
        self.landed(identifier)
        self.assertEqual(self.runs()[0], 3)

    def test_a_round_that_was_interrupted_leaves_nothing(self):
        identifier = self.submit()
        self.stop_after_one()
        self.assertIsNotNone(self.passes())
        real = mq.Worker.gate_ended
        def ended(worker, lane, *arguments, **options):
            real(worker, lane, *arguments, **options)
            raise Stopped
        with patch.object(mq.Worker, "gate_ended", ended), self.assertRaises(Stopped): self.rounds()
        self.assertIsNone(self.passes())
        self.rounds()
        self.assertEqual(self.runs(), (2, 2))
        self.landed(identifier)

    def test_a_round_that_held_the_queue_leaves_nothing(self):
        identifier = self.submit()
        with patch.object(mq.Worker, "out_of_space", return_value="the volume is full"): self.rounds()
        self.assertIsNotNone(self.queue().held())
        self.assertIsNone(self.passes())
        self.verdict.unlink()
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(io.StringIO()): mq.resume(self.repo)
        self.rounds()
        self.assertEqual(self.runs(), (2, 2))
        self.landed(identifier)

    def test_a_round_with_a_failed_lane_leaves_nothing(self):
        identifier = self.submit()
        self.verdict.write_text("1")
        with patch.object(mq.Worker, "settle", return_value=None), contextlib.redirect_stdout(io.StringIO()): self.work()
        self.assertEqual(self.state(identifier)["state"], mq.FAILED)
        self.assertIsNone(self.passes())
        before = self.runs()[0]
        self.verdict.unlink()
        again, = self.add("feature")
        self.rounds()
        self.assertEqual(self.runs()[0], before + 1)
        self.landed(again)

    def test_a_lane_that_passed_only_once_a_stopped_lanes_files_were_set_aside(self):
        """The lane failed first, so its pass is no plain one (vocaro/queuekeeper#438)."""
        self.status.write_text("1")
        def aside(worker, lane, log):
            if lane != "gate" or not self.status.exists(): return None
            self.status.unlink()
            return "a fixture set files aside"
        identifier = self.submit()
        with patch.object(mq.Worker, "set_aside_for", aside):
            self.rounds(lambda: self.assertIsNone(self.passes()))
        self.assertEqual(self.runs(), (3, 2))
        self.landed(identifier)


class NotOffered(Rounds):
    """What leaves nothing for the next round, or not a lane: each beside a round that differs in that alone."""

    def planned(self, *words):
        """End integration's runs as words say (PLANNED), reported by a plugin of the project's own."""
        kit, self.plan = self.base / "kit", self.base / "plan"
        kit.mkdir()
        (kit / "endings.py").write_text(ENDINGS)
        self.plan.write_text(" ".join(words))
        (self.repo / "tools").mkdir()
        (self.repo / "tools/qk").write_text(PLANNED)
        run(self.repo, "git", "add", "tools/qk")
        self.settings["plugins"] = [{"module": "endings", "path": str(kit)}]
        self.settings["lanes"]["integration"]["command"] = [
            "python3", "tools/qk", "unittest", "-s", "tests", str(self.others), str(self.plan)]
        self.publish(self.settings)

    def nothing_then_a_pass(self, word):
        """A round that ends as word says leaves nothing; the next, unmeasured for no known cause, leaves gate's pass,
        which the third uses."""
        self.planned(word, "3")
        with patch.object(mq, "checked_before_running"): identifier = self.submit()
        left = []
        said = self.rounds(*[lambda: left.append(self.passes())] * 2)
        self.landed(identifier)
        self.assertEqual([list((each or {}).get("lanes", {})) for each in left], [[], ["gate"]], said)
        self.assertEqual(self.runs(), (2, 3), said)
        return said

    def test_a_fault_of_this_mac(self):
        self.nothing_then_a_pass("fault")

    def test_a_crash_of_a_devices_system_process(self):
        self.assertIn("systemui crashed", self.nothing_then_a_pass("crash"))

    def test_a_gate_that_failed_after_its_tests_all_passed(self):
        self.nothing_then_a_pass("voided")

    def test_a_lost_access(self):
        self.nothing_then_a_pass(str(mq.remote.LOST_ACCESS))

    def test_a_wrong_setup(self):
        self.nothing_then_a_pass(str(mq.remote.MISCONFIGURED))

    def test_a_fault_of_another_mac(self):
        dispatch = self.base / "dispatch"
        dispatch.mkdir()
        def dispatched(root, lane, began):
            if lane != "integration" or self.runs()[1] != 1: return None, None
            head = run(root, "git", "rev-parse", "HEAD")
            (dispatch / "source.json").write_text(json.dumps({
                "head": head, "commit": head, "dispatched": began + 1, "host": "fixture-remote", "lane": lane,
                "local": {"name": "Fixture-Sender"}, "result": {
                    "stage": "work", "exitStatus": mq.lane_results.UNMEASURED, "stopped": False,
                    "host": {"name": "Fixture-Receiver"}, "receipt": {
                        "project": {"revision": head}, "outcome": "unmeasured", "hostFault": True,
                        "hostFaultKind": mq.plugins.HOST_BUILD_CACHE, "mac": "Fixture-Receiver",
                        "dispatchedFrom": "Fixture-Sender"}}}))
            return dispatch, "fixture-remote"
        with patch.object(mq.remote, "dispatch", side_effect=dispatched), \
                patch.object(mq.remote, "here_unfit", return_value=None):
            self.assertIn("host build-cache fault", self.nothing_then_a_pass("3"))

    def test_each_cause_alone_leaves_nothing(self):
        """leave_passes refuses each by itself, though the round above also ends before it for some of them."""
        self.submit()
        self.stop_after_one()
        record = self.queue().take_round_passes()
        worker = mq.Worker(self.queue())
        def left(result=mq.lane_results.UNMEASURED, runner=None, **fields):
            worker.round_account = {key: value for key, value in record.items() if key != "lanes"}
            worker.round_ran, worker.reused_gates = record["lanes"], {}
            worker.void_cause = worker.gate_host_fault = worker.gate_remote_host_fault = worker.gate_system_crash = None
            for name, value in fields.items(): setattr(worker, name, value)
            with contextlib.redirect_stdout(io.StringIO()): worker.leave_passes(runner or worker, result)
            return self.queue().take_round_passes()
        for result in (mq.lane_results.UNMEASURED, mq.resources.BUSY): self.assertEqual(left(result), record)
        for name in ("void_cause", "gate_host_fault", "gate_remote_host_fault", "gate_system_crash"):
            with self.subTest(name): self.assertIsNone(left(**{name: "a cause"}))
        for result in (mq.remote.LOST_ACCESS, mq.remote.MISCONFIGURED, 1, mq.WITHDRAWN):
            with self.subTest(result=result): self.assertIsNone(left(result))
        self.assertIsNone(left(runner=mq.Worker(self.queue())))
        self.assertEqual(left(), record)

    def test_a_lane_a_function_map_narrowed(self):
        self.settings["lanes"]["gate"]["command"] = ["python3", "lane.py", str(self.counter), str(self.status)]
        self.publish(self.settings)
        choice = {"names": ["unit.test_a.A"], "selected": 1, "total": 4, "map": "abcdef123456", "behind": 3,
                  "left": "the rest enter nothing the batch changes", "why": {"unit.test_a.A": "x"}}
        chosen = [{"gate": choice}, {}, {}]
        identifier, left = self.submit(), []
        with patch.object(mq.Worker, "narrow", lambda *_arguments: chosen.pop(0)):
            said = self.rounds(*[lambda: left.append(self.passes())] * 2)
        self.assertIn("gate: only", said)
        self.landed(identifier)
        self.assertEqual([list((each or {}).get("lanes", {})) for each in left], [[], ["gate"]], said)
        self.assertEqual(self.runs(), (2, 3), said)

    def test_a_group_of_which_the_paths_selected_some_lanes(self):
        lanes = self.settings["lanes"]
        lanes["one"] = {**lanes["gate"], "inputs": ["src/**"]}
        lanes["two"] = {"command": ["python3", "-c", "pass"], "inputs": ["app/**"]}
        lanes["gate"] = {"parallel": ["one", "two"]}
        self.publish(self.settings)
        for path, offered, runs in (("src/a.py", [], (2, 2)), ("both", ["gate"], (3, 4))):
            with self.subTest(path):
                self.verdict.write_text("3")
                if path == "both":
                    self.commit("src/b.py", "both")
                    (self.repo / "app").mkdir()
                    (self.repo / "app/b.py").write_text("x")
                    run(self.repo, "git", "add", "app")
                    run(self.repo, "git", "commit", "-qm", "Add app/b.py")
                else: self.commit(path, "both")
                identifier, left = self.add("both")[0], []
                said = self.rounds(lambda: left.append(self.passes()))
                self.landed(identifier)
                self.assertEqual(list((left[0] or {}).get("lanes", {})), offered, said)
                self.assertEqual(self.runs(), runs, said)


class Proof(Rounds):
    """What gate_reuse.from_round asks of a pass, one thing changed at a time, beside the control that it is accepted."""

    def setUp(self):
        super().setUp()
        self.submit()
        self.stop_after_one()
        self.record = self.passes()
        self.source = self.record["lanes"]["gate"]
        self.checkout = self.queue().checkout
        self.path = mq.remote.store(self.repo) / self.source["commit"] / "gate.json"
        self.kept = self.path.read_text()
        self.environment = mq.environment()
        self.on = gate_reuse.conditions(self.environment)

    def reused(self, source=None, toolkit=None, on=None):
        return gate_reuse.from_round(self.checkout, self.settings, "gate", source or self.source, self.source["commit"],
                                     toolkit or os.environ["QUEUEKEEPER_ROOT"], self.environment, self.environment,
                                     on or self.on)

    def test_each_part_of_the_receipt_must_prove_the_pass(self):
        self.assertEqual(self.reused(), self.source)
        def receipt(**fields): return lambda kept: kept["result"]["receipt"].update(fields)
        def without(name): return lambda kept: kept["result"]["receipt"].pop(name)
        clean = {"workingChangesSHA256": mq.remote.CLEAN}
        toolkit = json.loads(self.kept)["result"]["receipt"]["toolkit"]
        changes = {
            "another toolkit": receipt(toolkit={"revision": "0" * 40, **clean}),
            "a changed toolkit": receipt(toolkit={**toolkit, "workingChangesSHA256": "0"}),
            "no toolkit": without("toolkit"),
            "another commit": receipt(project={"revision": "0" * 40, **clean}),
            "a changed tree": receipt(project={"revision": self.source["commit"], "workingChangesSHA256": "0"}),
            "another Mac": receipt(mac="Another-Mac"),
            "no Mac": without("mac"),
            "pinned siblings": receipt(siblings={"tools": {"commit": "0" * 40}}),
            "a policy": receipt(policy="0" * 40),
            "isolation": receipt(isolation={"state": "released"}),
            "other inputs or another definition": receipt(gateInputs={"version": 1, "digest": "0"}),
            "no inputs": without("gateInputs"),
            "too few tests": receipt(tests={"executed": 0, "skipped": 0}),
            "a run on another Mac": lambda kept: kept.update(ranOn="second Mac"),
            "a run with arguments": lambda kept: kept.update(arguments=["one"]),
            "another lane": lambda kept: kept.update(lane="integration"),
            "a failure": lambda kept: kept["result"].update(exitStatus=1, outcome="failed"),
            "no verdict": lambda kept: kept["result"].update(outcome="unmeasured"),
            "a stopped run": lambda kept: kept["result"].update(stopped=True),
        }
        for name, change in changes.items():
            with self.subTest(name):
                kept = json.loads(self.kept)
                change(kept)
                self.path.write_text(json.dumps(kept))
                # The source names the changed receipt, so that only the change can refuse it.
                self.assertIsNone(self.reused({**self.source, "receipt": gate_reuse.digest(kept)}))
        with self.subTest("a receipt replaced since"):
            self.path.write_text(json.dumps({**json.loads(self.kept), "checkout": "another"}))
            self.assertIsNone(self.reused())
        self.path.write_text(self.kept)
        self.assertEqual(self.reused(), self.source)

    def test_the_source_must_be_whole_and_the_conditions_hold(self):
        for name in self.source:
            if name == "round": continue  # it only names the run
            with self.subTest(missing=name):
                self.assertIsNone(self.reused({key: value for key, value in self.source.items() if key != name}))
        self.assertIsNone(self.reused(on="another"))
        self.assertIsNone(self.reused(toolkit=self.repo))
        with patch.object(gate_reuse, "conditions", return_value=None): self.assertIsNone(self.reused())
        self.assertEqual(self.reused(), self.source)

    def test_another_tree_is_refused(self):
        run(self.repo, "git", "checkout", "-q", "-B", "other", "origin/main")
        self.assertIsNone(gate_reuse.from_round(
            self.checkout, self.settings, "gate", self.source, run(self.repo, "git", "rev-parse", "HEAD"),
            os.environ["QUEUEKEEPER_ROOT"], self.environment, self.environment, self.on))

    def test_a_pass_that_needed_a_nested_retry_is_not_offered(self):
        directory = self.checkout / ".build/queuekeeper/gate"
        def offered():
            return gate_reuse.lane_pass(self.checkout, "gate", self.source["commit"], directory, "round", self.base / "log")
        self.assertEqual(offered()["receipt"], self.source["receipt"])
        with patch.object(gate_reuse.lane_record, "scan", return_value=([], [{}], [], [], [])):
            self.assertIsNone(offered())
        with patch.object(gate_reuse.lane_record, "scan", return_value=([], [], ["unreadable"], [], [])):
            self.assertIsNone(offered())
        receipt = json.loads((directory / "source.json").read_text())
        (directory / "source.json").write_text(json.dumps({**receipt, "mac": "another run"}))
        self.assertIsNone(offered())

    def test_the_conditions_name_all_they_read_and_leave_out_only_the_round(self):
        name = mq.resources.QUEUE_ROUND
        self.assertEqual(gate_reuse.conditions({**self.environment, name: "a round"}), self.on)
        self.assertNotEqual(gate_reuse.conditions({**self.environment, "OTHER": "1"}), self.on)
        for target, attribute, value in ((offload_host, "mac_name", "Another-Mac"), (offload_host, "output", "99Z999"),
                                         (gate_reuse.platform, "mac_ver", ("99.0", ("", "", ""), "arm64")),
                                         (gate_reuse.plugins, "dispatch_matches", [{"expected": {"xcode": "99"}}])):
            with self.subTest(attribute), patch.object(target, attribute, return_value=value):
                self.assertNotIn(gate_reuse.conditions(self.environment), (None, self.on))
        with patch.object(offload_host, "output", return_value=None):
            self.assertIsNone(gate_reuse.conditions(self.environment))

    def test_pruning_keeps_the_log_of_a_pass_the_next_round_may_use(self):
        worker = mq.Worker(self.queue())
        log = Path(self.source["log"])
        os.utime(log, (1, 1))
        with patch.object(mq, "KEPT_LOGS", 1): worker.prune()
        self.assertTrue(log.exists())
        worker.queue.take_round_passes()
        with patch.object(mq, "KEPT_LOGS", 1): worker.prune()
        self.assertFalse(log.exists())

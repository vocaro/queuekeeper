"""The merge queue against real Git repositories: bisecting a failed batch and stacked gates."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper import agent_results, merge_queue as mq
import host_isolation
from host_isolation import stretched

from test_support import farm as farm_fixture
from test_support.queue import Fixture, run
from test_support.queue_parts import BOTH_HERE

shard_by = "class"


# Capacity readings (offload_host.capacity) of a Mac with room for a lane, and of one that admission declines: its CPU over
# its limit while admitted work runs there (remote.spare).
ROOMY = {"slots": 2, "slotsMax": 4, "busy": [], "cpuBusy": 10, "busyLimit": 90, "memory": 1}


CROWDED = {**ROOMY, "busy": [0], "cpuBusy": 98}


class BothHalves(Fixture):
    """A bisect's two halves gate at once, the newer beside the older, one on each Mac.
    Here both run on this Mac, as the fixture has no other Mac: the newer half is not kept off the older half's Mac
    (BOTH_HERE), and every lane may go to another Mac (offerable)."""
    def setUp(self):
        super().setUp()
        for name, value in (("apart", BOTH_HERE), ("BESIDE_POLL", 0.02), ("offerable", lambda config, lanes: None)):
            patcher = patch.object(mq, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def worked(self):
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        return said.getvalue()

    @staticmethod
    def rounds(log):
        """The rounds the worker ran, each one gate of the batch or of a bisect's older half."""
        return sum(1 for line in log.splitlines() if " testing " in line and "newer half" not in line
                   and "of the bisect" not in line)

    def test_the_good_older_half_lands_and_the_newer_bisects_at_once(self):
        """[a b bad d] fail; [a b] and [bad d] gate at once, and a b land; [bad] and [d] at once: bad comes back and d
        lands. The same 5 gates as one half at a time, in 3 rounds rather than 5."""
        for name in ("a", "b", "bad", "d"): self.commit(name, name)
        ids = self.add("a", "b", "bad", "d")
        log = self.worked()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "landed", "failed", "landed"])
        # And bad on the main before a b landed, where it fails too, so it names neither (vocaro/queuekeeper#263).
        self.assertEqual(self.gates(), 6)
        self.assertEqual(self.rounds(log), 3, log)
        self.assertIn("comes back alone", log)
        self.assertIn("testing the newer 2 entries of the bisect", log)
        self.assertIn("newer half: 2 commits fail together here too: they bisect once the older half has", log)
        self.assertIn("testing the newer 1 entry of the bisect", log)
        self.assertNotIn("bad", self.main_files())

    def test_a_branch_built_on_the_older_half_does_not_gate_beside_it_without_it(self):
        """[a bad two d] fail, two built on bad: the newer half, [two d], would land bad's commits if it gated on main
        beside the older one, so it waits, and two comes back with bad (vocaro/queuekeeper#644)."""
        self.commit("a", "a"); self.commit("bad", "bad")
        self.commit("more", "two", start="bad")
        self.commit("d", "d")
        ids = self.add("a", "bad", "two", "d")
        log = self.worked()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "failed", "conflict", "landed"], log)
        self.assertIn(f"{ids[2]} does not apply to origin/main without it", log)
        self.assertNotIn("more", self.main_files())
        self.assertNotIn("bad", self.main_files())

    def test_the_good_newer_half_lands_while_the_older_bisects(self):
        """[a bad c d] fail; [a bad] and [c d] at once: c d land first, ahead of a, and [a] and [bad] gate at once."""
        for name in ("a", "bad", "c", "d"): self.commit(name, name)
        ids = self.add("a", "bad", "c", "d")
        log = self.worked()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "failed", "landed", "landed"])
        self.assertEqual(self.gates(), 5)
        self.assertEqual(self.rounds(log), 3, log)
        subjects = run(self.repo, "git", "log", "--format=%s", "origin/main").splitlines()
        self.assertLess(subjects.index("Add a"), subjects.index("Add d"))  # a, newest first, landed after c and d

    def test_the_newer_halfs_rejection_says_the_load_and_that_its_tests_are_unknown(self):
        """The rejection Beside settles itself, from the half that ran beside the older one, adds what a lone one does."""
        for name in ("a", "bad", "c", "d"): self.commit(name, name)
        ids = self.add("a", "bad", "c", "d")
        self.worked()
        why = self.state(ids[1])["why"]
        self.assertIn("fix it and add it again. While gate ran on this Mac, the one-minute load was highest 3", why)
        self.assertIn("Which tests failed could not be determined (gate's summary names no failed test; its tests: no "
                      "test counts in its log), so whether this entry changes their files is unknown", why)

    def test_two_that_pass_alone_come_back_naming_each_other(self):
        """Each passes alone, and together they fail: both come back, each naming the other by ID and commit
        (conflictWith), rather than the older landing and the newer coming back alone with no word of why. The pair,
        its halves at once, and the pair again on the main the search runs on: 3 rounds' gates, 4 in all."""
        self.commit("left", "left"); self.commit("right", "right")
        ids = self.add("left", "right")
        log = self.worked()
        left, right = (self.state(i) for i in ids)
        self.assertEqual([left["state"], right["state"]], ["failed", "failed"])
        self.assertEqual(left["conflictWith"], [{"id": ids[1], "sha": right["tip"], "state": "failed"}])
        self.assertEqual(right["conflictWith"], [{"id": ids[0], "sha": left["tip"], "state": "failed"}])
        self.assertIn(f"the queue's lanes fail on this commit together with {ids[1]} at {right['tip']}, though each "
                      "passes alone on top of origin/main", left["why"])
        self.assertIn(f"together with {ids[0]} at {left['tip']}", right["why"])
        self.assertIn("each half passed, though the 2 failed together", log)
        self.assertIn("2 of the 2 sent back after 1 probe", log)
        self.assertEqual(self.gates(), 4)
        self.assertNotIn("left", self.main_files())
        self.assertNotIn("right", self.main_files())
        for entry, other in ((left, right), (right, left)):
            result = agent_results.lookup(mq.Queue(self.repo), entry["id"])
            self.assertEqual(result["failure"]["category"], "fails-together")
            self.assertEqual(result["conflictWith"], [{"id": other["id"], "sha": other["tip"], "state": "failed"}])
            self.assertEqual(result["recovery"]["reasonCode"], "entry-fails-together")
            self.assertEqual(result["recovery"]["conflictWith"], result["conflictWith"])
            self.assertIn(["qk", "--project", str(self.repo.resolve()), "queue", "result", other["id"], "--json"],
                          result["recovery"]["suggestedCommands"])

    def test_the_fewest_that_fail_together_come_back_and_the_rest_land(self):
        """[a left right d] fail, and both halves, [a left] and [right d], pass: the search drops a and d, keeping
        left and right, which come back naming each other, and a and d gate again and land."""
        for name in ("a", "left", "right", "d"): self.commit(name, name)
        ids = self.add("a", "left", "right", "d")
        log = self.worked()
        states = [self.state(i) for i in ids]
        self.assertEqual([state["state"] for state in states], ["landed", "failed", "failed", "landed"])
        self.assertEqual(states[1]["conflictWith"], [{"id": ids[2], "sha": states[2]["tip"], "state": "failed"}])
        self.assertEqual(states[2]["conflictWith"], [{"id": ids[1], "sha": states[1]["tip"], "state": "failed"}])
        # The whole, [left right d], [left d], [left right], then left and right alone, two at once
        # (vocaro/queuekeeper#262), and the search's cost in the round's events.
        self.assertIn("2 of the 4 sent back after 6 probes, 1 pair of them at once, in ", log)
        self.assertIn("the other 2 gate again", log)
        self.assertLessEqual({"a", "d"}, self.main_files())
        searches = mq.events.read(mq.Queue(self.repo).directory, kinds=["round.together"])
        self.assertEqual([(event["probes"], event["atOnce"]) for event in searches], [(6, 1)])

    def test_a_probe_that_fails_only_by_tests_that_pass_alone_drops_no_entry(self):
        """[a left right d]: the probe of [left d] fails, but its failed test passes alone on rerun, so it is no proof
        and right, which left needs, stays; until vocaro/queuekeeper#260 it was dropped, and left and d came back
        naming each other."""
        for name in ("a", "left", "right", "d"): self.commit(name, name)
        ids = self.add("a", "left", "right", "d")
        flaky = frozenset((ids[1], ids[3]))
        gate, rerun, flaked = mq.Probe.gate, mq.Probe.rerun, []
        def flaky_gate(worker, lanes, round_name, where=(), cancel=None, quick=None):
            if frozenset(worker.gating) == flaky:
                flaked.append(round_name)
                log = self.base / f"{round_name}.log"
                log.write_text("a flaky failure\n")
                worker.failed_lane = "gate"
                return 1, log
            return gate(worker, lanes, round_name, where, cancel, quick)
        def flaky_rerun(worker, config, applied, base, head, log, round_name):
            if frozenset(entry["id"] for entry in applied) == flaky:
                return mq.Evidence(passed_alone=True)
            return rerun(worker, config, applied, base, head, log, round_name)
        with patch.object(mq.Probe, "gate", flaky_gate), patch.object(mq.Probe, "rerun", flaky_rerun):
            log = self.worked()
        self.assertEqual(len(flaked), 1)
        states = [self.state(i) for i in ids]
        self.assertEqual([state["state"] for state in states], ["landed", "failed", "failed", "landed"], log)
        self.assertEqual(states[1]["conflictWith"], [{"id": ids[2], "sha": states[2]["tip"], "state": "failed"}])
        self.assertIn(f"{ids[1]}, {ids[3]} fail only by tests that pass alone, which is no proof, so none of them is "
                      "dropped", log)

    def test_a_flake_in_either_halfs_first_lane_does_not_land_it_past_a_later_lane_that_fails(self):
        """[good broken], then [broken good], fail in the second lane. Alone, broken's half also fails the first lane by
        a test that passes alone, which must not land it: the second lane, which had not run, still has to pass."""
        step = ("import os, pathlib, sys\n"
                "name, alone = sys.argv[1], len(sys.argv) > 2\n"
                "broken, good = pathlib.Path('broken').exists(), list(pathlib.Path('.').glob('good'))\n"
                "failed = broken if name == 'second' else broken and not good and not alone\n"
                "folder = pathlib.Path(os.environ.get('QUEUEKEEPER_RESULTS_DIR', '.'))\n"
                "if not alone:\n"
                "    folder.mkdir(parents=True, exist_ok=True)\n"
                "    (folder / 'junit.xml').write_text(\"<testsuite><testcase classname='step' name='\" + name + \"'>\"\n"
                "        + ('<failure/>' if failed else '') + '</testcase></testsuite>')\n"
                "sys.exit(failed)\n")
        (self.repo / "step.py").write_text(step)
        run(self.repo, "git", "add", "step.py")
        config = self.config()
        for name in ("first", "second"):
            config["lanes"][name] = {"command": ["python3", "step.py", name], "timeout": 600, "failedTests": {
                "results": "junit.xml", "rerun": ["python3", "step.py", name, "{test}"], "paths": ["step.py"]}}
        config["queue"]["lanes"] = ["first", "second"]
        self.publish(config, "Gate on two lanes")
        self.enterContext(patch.object(mq, "RERUNS", 1))
        for order in (("good", "broken"), ("broken", "good")):
            with self.subTest(order=order):
                # The flake needs a main without good: each order starts from this one.
                run(self.repo, "git", "push", "-qf", "origin", f"{self.start_of_main()}:main")
                for name in order: self.commit(name, "-".join((*order, name)))
                ids = self.add(*("-".join((*order, name)) for name in order))
                log = self.worked()
                states = {name: self.state(i)["state"] for name, i in zip(order, ids)}
                self.assertEqual(states, {"good": "landed", "broken": "failed"}, log)
                self.assertIn("every failed test passed alone", log)
                self.assertNotIn("broken", self.main_files())

    def start_of_main(self):
        """origin/main as it was when first asked."""
        run(self.repo, "git", "fetch", "-q", "origin")
        self.first_main = getattr(self, "first_main", None) or run(self.repo, "git", "rev-parse", "origin/main")
        return self.first_main

    def test_a_half_that_passes_by_its_flakes_still_starts_the_search(self):
        """The newer half [right] fails a test that passes alone on rerun, and the older [left] passes: both count as
        passed, so the two come back naming each other, the flake named apart, rather than left landing and right
        coming back alone (vocaro/queuekeeper#261)."""
        self.commit("left", "left"); self.commit("right", "right")
        ids = self.add("left", "right")
        gate, rerun, flaked = mq.Beside.gate, mq.Beside.rerun, []
        test = "tests.test_fixture.Fixture.test_flaky"
        def flaky_gate(worker, lanes, round_name, where=(), cancel=None, quick=None):
            if worker.label == "newer half" and not flaked:
                flaked.append(round_name)
                log = self.base / f"{round_name}.log"
                log.write_text("a flaky failure\n")
                return 1, log
            return gate(worker, lanes, round_name, where, cancel, quick)
        def flaky_rerun(worker, config, applied, base, head, log, round_name):
            if worker.label == "newer half":
                return mq.Evidence(mq.failure_evidence.LAND, flakes=[
                    {"test": test, "commit": head, "gateLog": str(log), "rerunLogs": [], "mac": "fixture"}])
            return rerun(worker, config, applied, base, head, log, round_name)
        with patch.object(mq.Beside, "gate", flaky_gate), patch.object(mq.Beside, "rerun", flaky_rerun):
            log = self.worked()
        self.assertEqual(len(flaked), 1)
        left, right = (self.state(i) for i in ids)
        self.assertEqual([left["state"], right["state"]], ["failed", "failed"], log)
        self.assertEqual(right["conflictWith"], [{"id": ids[0], "sha": left["tip"], "state": "failed"}])
        self.assertIn(f"each half passed, though the 2 failed together (once {test} passed alone on rerun)", log)
        self.assertIn(f"The bisect's halves passed only once {test} passed alone on rerun, flakes this failure is not.",
                      right["why"])
        self.assertNotIn("left", self.main_files())

    def test_a_halfs_flakes_record_the_search_rather_than_a_landing(self):
        """As above, the newer half [right] passes by a flake, whose rerun chose the outcome of a batch that lands
        (Worker.hold_flakes, as weigh_failure's last step calls it). The search runs instead, so the flake's record,
        on the entry, the tracker and the test.flaky event, says what the search did, not that the batch landed
        (vocaro/queuekeeper#302)."""
        self.commit("left", "left"); self.commit("right", "right")
        ids = self.add("left", "right")
        gate, rerun, flaked = mq.Beside.gate, mq.Beside.rerun, []
        test = "tests.test_fixture.Fixture.test_flaky"
        landed = "No commit of the batch's 1 changes its module or a file it imports, so the batch landed."
        def flaky_gate(worker, lanes, round_name, where=(), cancel=None, quick=None):
            if worker.label == "newer half" and not flaked:
                flaked.append(round_name)
                log = self.base / f"{round_name}.log"
                log.write_text("a flaky failure\n")
                return 1, log
            return gate(worker, lanes, round_name, where, cancel, quick)
        def flaky_rerun(worker, config, applied, base, head, log, round_name):
            if worker.label == "newer half":
                flakes = [{"test": test, "commit": head, "gateLog": str(log), "rerunLogs": [], "mac": "fixture"}]
                worker.hold_flakes(flakes, applied, {}, landed)
                return mq.Evidence(mq.failure_evidence.LAND, flakes=flakes)
            return rerun(worker, config, applied, base, head, log, round_name)
        with patch.object(mq.Beside, "gate", flaky_gate), patch.object(mq.Beside, "rerun", flaky_rerun):
            log = self.worked()
        left, right = (self.state(i) for i in ids)
        self.assertEqual([left["state"], right["state"]], ["failed", "failed"], log)
        said = (f"Both halves of the bisect passed, this one only once its failed tests passed alone, so it did not "
                f"land: the search for the entries that fail together ran instead, and sent back {ids[0]}, {ids[1]}.")
        [flake] = right["flakes"]
        self.assertEqual(flake["outcome"], said)
        self.assertNotIn("flakes", left)
        self.assertEqual([tracked["outcome"] for tracked in self.tracked], [said])
        [event] = mq.events.read(mq.Queue(self.repo).directory, kinds=["test.flaky"])
        self.assertEqual((event["test"], event["landed"], event["entries"]), (test, False, [ids[1]]))

    def test_a_halfs_flakes_still_record_a_landing_when_no_search_runs(self):
        """Negative control: the newer half [d] passes by a flake while the older [bad] fails, so no search runs, d
        lands as before, and its flake's record says the batch landed."""
        for name in ("a", "b", "bad", "d"): self.commit(name, name)
        ids = self.add("a", "b", "bad", "d")
        gate, rerun, flaked = mq.Beside.gate, mq.Beside.rerun, []
        test = "tests.test_fixture.Fixture.test_flaky"
        landed = "No commit of the batch's 1 changes its module or a file it imports, so the batch landed."
        def flaky_gate(worker, lanes, round_name, where=(), cancel=None, quick=None):
            if worker.label == "newer half" and [entry["id"] for entry in worker.newer] == [ids[3]] and not flaked:
                flaked.append(round_name)
                log = self.base / f"{round_name}.log"
                log.write_text("a flaky failure\n")
                return 1, log
            return gate(worker, lanes, round_name, where, cancel, quick)
        def flaky_rerun(worker, config, applied, base, head, log, round_name):
            if worker.label == "newer half" and flaked:
                flakes = [{"test": test, "commit": head, "gateLog": str(log), "rerunLogs": [], "mac": "fixture"}]
                worker.hold_flakes(flakes, applied, {}, landed)
                return mq.Evidence(mq.failure_evidence.LAND, flakes=flakes)
            return rerun(worker, config, applied, base, head, log, round_name)
        with patch.object(mq.Beside, "gate", flaky_gate), patch.object(mq.Beside, "rerun", flaky_rerun):
            log = self.worked()
        self.assertEqual(len(flaked), 1, log)
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "landed", "failed", "landed"], log)
        self.assertNotIn("each half passed", log)
        self.assertEqual([flake["outcome"] for flake in self.state(ids[3])["flakes"]], [landed])
        [event] = mq.events.read(mq.Queue(self.repo).directory, kinds=["test.flaky"])
        self.assertTrue(event["landed"])

    def test_a_probe_with_no_verdict_starts_the_bisect_again_from_its_halves(self):
        """A probe that gives no verdict blames nobody: every entry waits again, and the next round gates the halves
        again, whose search then ends as any does."""
        self.commit("left", "left"); self.commit("right", "right")
        ids = self.add("left", "right")
        real, declined = mq.Beside.gate, []
        def gate(worker, lanes, round_name, where=(), cancel=None, quick=None):
            if worker.label == mq.TOGETHER and not declined:
                declined.append(round_name)
                worker.ran_where = ""
                return mq.resources.BUSY, None
            return real(worker, lanes, round_name, where, cancel, quick)
        with patch.object(mq.Beside, "gate", gate):
            log = self.worked()
        self.assertEqual(len(declined), 1)
        self.assertIn(f"the search for the entries that fail together ended without a verdict on {ids[0]}, {ids[1]}: "
                      "the bisect starts again from its halves", log)
        self.assertEqual([self.state(i)["state"] for i in ids], ["failed", "failed"])
        self.assertEqual(log.count("each half passed, though the 2 failed together"), 2, log)

    def slept_newer_half(self, slept_test="test_bad"):
        """A gate whose failures name test_bad in qk run's summary, as a failed test that the run names does. The
        newer half's first failing gate is left unmeasured as qk run leaves a run this Mac slept through: its summary
        names slept_test, and it exits 3 (cli.slept_through, vocaro/queuekeeper#531)."""
        real, slept = mq.Worker.gate, []
        def gate(worker, lanes, round_name, *arguments, **options):
            status, log = real(worker, lanes, round_name, *arguments, **options)
            if status != 1 or log is None: return status, log
            if getattr(worker, "label", None) == "newer half" and not slept:
                slept.append(round_name)
                with log.open("a") as text:
                    text.write("queuekeeper: unmeasured: this Mac (Fixture) slept for 1153 s while gate ran, and a "
                               "test's time limit runs on through a sleep while nothing runs, so its failures say "
                               "nothing of the commits it ran\n"
                               "qk run gate: unmeasured (exit 3), on this Mac\n"
                               f"  tests: 4 passed, 1 failed, 0 skipped, 0 unmeasured\n  failed: {slept_test} at bad:1\n")
                return mq.lane_results.UNMEASURED, log
            with log.open("a") as text:
                text.write("qk run gate: failed (exit 1), on this Mac\n"
                           "  tests: 4 passed, 1 failed, 0 skipped, 0 unmeasured\n  failed: test_bad at bad:1\n")
            return status, log
        return patch.object(mq.Worker, "gate", gate), slept

    def test_a_newer_half_the_mac_slept_through_that_repeats_the_failure_bisects_at_once(self):
        """[a b bad d] fail by test_bad; [a b] lands, and [bad d], left unmeasured by a sleep, fails by test_bad too: it
        is split as a failure splits it, not gated whole again, so the bisect takes the same 3 rounds."""
        for name in ("a", "b", "bad", "d"): self.commit(name, name)
        ids = self.add("a", "b", "bad", "d")
        patcher, slept = self.slept_newer_half()
        with patcher: log = self.worked()
        self.assertEqual(len(slept), 1, log)
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "landed", "failed", "landed"], log)
        self.assertIn("newer half: no verdict only because this Mac slept, and the run failed only by test_bad, as a "
                      "measured gate of this bisect did: the 2 are split as a failure splits them", log)
        self.assertNotIn("newer half: no verdict (exit 3)", log)
        self.assertEqual(self.rounds(log), 3, log)
        self.assertIn("testing the newer 1 entry of the bisect", log)

    def test_a_slept_half_that_fails_by_another_test_gives_no_verdict(self):
        """A failure the bisect has not measured may be the sleep's own, such as a time limit: no verdict, as before."""
        for name in ("a", "b", "bad", "d"): self.commit(name, name)
        ids = self.add("a", "b", "bad", "d")
        patcher, slept = self.slept_newer_half("test_timed")
        with patcher: log = self.worked()
        self.assertEqual(len(slept), 1, log)
        self.assertIn("newer half: no verdict (exit 3)", log)
        self.assertNotIn("no verdict only because this Mac slept", log)
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "landed", "failed", "landed"], log)

    def test_a_lone_entry_the_mac_slept_through_is_not_sent_back_by_a_repeated_failure(self):
        """[a bad] fail; [bad] alone, left unmeasured by a sleep while failing as the batch did, gives no verdict and
        gates again: only a lane's verdict sends an entry back."""
        self.commit("a", "a"); self.commit("bad", "bad")
        ids = self.add("a", "bad")
        patcher, slept = self.slept_newer_half()
        with patcher: log = self.worked()
        self.assertEqual(len(slept), 1, log)
        self.assertIn("newer half: no verdict (exit 3)", log)
        self.assertNotIn("no verdict only because this Mac slept", log)
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "failed"], log)

    def one_half_at_a_time(self):
        """The bisect gates one half at a time, as on one Mac, while a second gate of a pair can still run beside the
        first (BOTH_HERE): no newer half goes beside the older."""
        return patch.object(mq.Worker, "beside", lambda worker, *arguments, **keywords: None)

    def test_a_lone_entry_is_gated_on_the_main_before_the_landings_beside_its_own_gate(self):
        """One half at a time, left lands and right then fails alone; its probe on the main before left landed ran
        beside its own gate, not after it, so naming left costs no wall time: 4 gates, one of them at once
        (vocaro/queuekeeper#263)."""
        self.commit("left", "left"); self.commit("right", "right")
        ids = self.add("left", "right")
        with self.one_half_at_a_time():
            log = self.worked()
        left, right = (self.state(i) for i in ids)
        self.assertEqual([left["state"], right["state"]], ["landed", "failed"], log)
        self.assertEqual(right["conflictWith"], [{"id": ids[0], "sha": left["tip"], "state": "landed"}])
        self.assertIn(f"gating {ids[1]} at ", log)
        self.assertIn("the main before this bisect's landings, beside its own gate", log)
        self.assertIn(f"it gated on ", log)
        self.assertIn(f"{ids[1]} sent back naming 1 landed entry after 1 probe, 1 pair of them at once", log)
        self.assertEqual(self.gates(), 4)
        searches = mq.events.read(mq.Queue(self.repo).directory, kinds=["round.together"])
        self.assertEqual([(event["probes"], event["atOnce"]) for event in searches], [(1, 1)])

    def test_a_lone_entry_that_fails_before_the_landings_too_comes_back_alone(self):
        """[a bad]: a lands, and bad fails alone, beside its probe on the main before a, where it fails too: it
        comes back alone, naming no one, after the same 4 gates."""
        self.commit("a", "a"); self.commit("bad", "bad")
        ids = self.add("a", "bad")
        with self.one_half_at_a_time():
            log = self.worked()
        a, bad = (self.state(i) for i in ids)
        self.assertEqual([a["state"], bad["state"]], ["landed", "failed"], log)
        self.assertNotIn("conflictWith", bad)
        self.assertIn("comes back alone", log)
        self.assertEqual(self.gates(), 4)

    def test_a_lone_entry_that_passes_cancels_its_probe_and_lands(self):
        """[a b bad]: a lands, then [b bad] fail, and b, gated alone beside its probe, passes: the probe is
        canceled, b lands, and bad comes back alone."""
        for name in ("a", "b", "bad"): self.commit(name, name)
        ids = self.add("a", "b", "bad")
        with self.one_half_at_a_time():
            log = self.worked()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "landed", "failed"], log)
        self.assertNotIn("conflictWith", self.state(ids[2]))
        self.assertNotIn(f"{ids[1]} fails alone", log)

    def test_a_newer_half_whose_admission_wait_expires_goes_back_behind_the_older_half(self):
        """If no other Mac admits the newer half within its wait, the bisect still falls back to serial gates."""
        for name in ("a", "bad", "c", "d"): self.commit(name, name)
        ids = self.add("a", "bad", "c", "d")
        real = mq.Beside.gate
        def declined(worker, lanes, round_name, where=(), cancel=None):
            worker.ran_where = ""
            return mq.resources.BUSY, None
        with patch.object(mq.Beside, "gate", declined):
            log = self.worked()
        self.assertIs(mq.Beside.gate, real)
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "failed", "landed", "landed"])
        self.assertEqual(self.gates(), 5)
        self.assertEqual(self.rounds(log), 5, log)
        self.assertIn(f"newer half: no verdict (exit {mq.resources.BUSY}): queued again, behind the older half", log)

    def test_the_newer_half_waits_for_admission_off_the_older_halfs_mac(self):
        queue = mq.Queue(self.repo)
        worker = mq.Worker(queue)
        for mac, where, excluded, result in [
            (mq.HERE_MAC, ("--offload-wait",), mq.remote.HERE, 1),
            (mq.lane_wait.farm_mac("worker"), (), "worker", 0),
            (mq.lane_wait.farm_mac("worker"), (), "worker", mq.lane_results.UNMEASURED),
        ]:
            with self.subTest(mac=mac, result=result), farm_fixture.only("worker", "gate-03"), \
                    patch.object(mq, "apart", APART):
                newer = mq.Beside(worker)
                newer.tip = "newer-tip"
                waiting, older_returning = threading.Event(), threading.Event()
                marks = []

                def older_gate(lanes, round_name):
                    self.assertTrue(waiting.wait(stretched(10)))
                    older_returning.set()
                    return result, None

                def newer_gate(lanes, round_name, *, where):
                    self.assertEqual(newer.environment[mq.remote.QUEUE_GATE_EXCLUDE], excluded)
                    mark = Path(newer.environment[mq.remote.QUEUE_GATE_RELEASE])
                    self.assertFalse(mark.exists())
                    marks.append(mark)
                    waiting.set()
                    self.assertTrue(older_returning.wait(stretched(10)))
                    if result not in mq.NO_VERDICT:
                        until = time.monotonic() + stretched(10)
                        while not mark.exists() and time.monotonic() < until:
                            time.sleep(0.02)
                        self.assertTrue(mark.exists())
                    else:
                        self.assertFalse(mark.exists())
                    return 0, None

                with patch.object(worker, "admitted_mac", return_value=mac), \
                        patch.object(worker, "gate", side_effect=older_gate), \
                        patch.object(newer, "gate", side_effect=newer_gate) as gate:
                    self.assertEqual(newer.both(worker, ["gate"], "older"), (result, None))
                gate.assert_called_once_with(["gate"], newer.round_name, where=where)
                self.assertEqual(newer.result, (0, None))
                self.assertEqual(len(marks), 1)
                self.assertFalse(marks[0].parent.exists())
                self.assertNotIn(mq.remote.QUEUE_GATE_RELEASE, newer.environment)

    def test_a_lane_that_runs_only_here_keeps_one_half_at_a_time(self):
        """Negative control: a lane that runs only on this Mac (offerable, whose own cases the test below covers)
        sends no newer half beside the older, and the bisect is as before: 5 gates in 5 rounds, and one more of bad on
        the main before a landed (vocaro/queuekeeper#263)."""
        self.commit("a", "a"); self.commit("bad", "bad"); self.commit("c", "c"); self.commit("d", "d")
        ids = self.add("a", "bad", "c", "d")
        why = "gate runs only on this Mac: the lane says: the fixture's reason"
        with patch.object(mq, "offerable", lambda config, lanes: why):
            log = self.worked()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "failed", "landed", "landed"])
        self.assertEqual(self.gates(), 6)
        self.assertEqual(self.rounds(log), 5, log)
        self.assertIn(f"the newer 2 of the bisect wait for the older half, since {why}", log)
        self.assertIn(f"the newer 1 of the bisect wait for the older half, since {why}", log)
        self.assertNotIn("newer half", log)

    def test_the_second_gate_of_a_pair_goes_to_any_mac_but_the_first_gates(self):
        """vocaro/queuekeeper#211: the first gate of a pair, a bisect's older half or a batch, is offered as any gate
        is, and the second is kept off whichever Mac admitted it, this Mac a candidate like every other. Until then
        the older half ran with --here and the newer ran remotely, and a stacked gate ran here whenever the
        farm had one other Mac and the batch gated there."""
        self.assertFalse(hasattr(mq, "HERE") or hasattr(mq, "BESIDE"))
        near, far = mq.lane_wait.farm_mac("worker"), mq.lane_wait.farm_mac("gate-03")
        for hosts in ((), ("worker",), ("worker", "gate-03")):
            # The first gate is on this Mac. Its companion waits elsewhere or makes an immediate offer.
            self.assertEqual(APART(mq.HERE_MAC, hosts, True),
                             (("--offload-wait",), None, "on another Mac, waiting there for one to admit them"))
            self.assertEqual(APART(mq.HERE_MAC, hosts, False),
                             (("--offload-only",), None, "on another Mac if it can start them now"))
        for hosts in (("worker",), ("worker", "gate-03")):
            # The first gate is on another Mac. Its companion can use any Mac but that one.
            self.assertEqual(APART(near, hosts, True),
                             ((), "worker", f"on a Mac other than {near}, which gates the batch below them"))
            self.assertEqual(APART(near, hosts, False),
                             (("--if-free",), "worker", f"on a Mac other than {near} if one can start them now"))
        self.assertEqual(APART(far, ("worker", "gate-03"), False)[:2], (("--if-free",), "gate-03"))
        # A Mac the farm does not list is none to keep away from, so nothing is placed by it.
        self.assertIsNone(APART(far, ("worker",), True))
        self.assertIsNone(APART("somewhere", (), False))
        self.assertEqual(OFFERABLE({"lanes": {"gate": {"command": ["x"], "resource": "heavy"}}}, ["gate"]), None)
        # A light gate, such as the toolkit's was, or one with no resource, is admitted and offered as every lane is
        # (the owner's decision, 2026-11-07), so its halves run one on each Mac; a self lane stays here.
        for resource in ({"resource": "light"}, {}):
            self.assertEqual(OFFERABLE({"lanes": {"gate": {"command": ["x"], **resource}}}, ["gate"]), None)
        self.assertEqual(OFFERABLE({"lanes": {"gate": {"command": ["x"], "resource": "self"}}}, ["gate"]),
                         "gate runs only on this Mac: a self lane runs where it starts, and its script admits each of "
                         "its parts")
        self.assertEqual(OFFERABLE({"lanes": {"gate": {"command": ["x"], "resource": "heavy", "here": "it builds the "
                                                      "app"}}}, ["gate"]), "gate runs only on this Mac: the lane says: "
                                                                              "it builds the app")
        self.assertEqual(OFFERABLE({"lanes": {}}, ["gate"]), "gate runs only on this Mac: it is no configured lane")

    def test_a_newer_entry_that_needs_an_older_one_waits_rather_than_come_back(self):
        """A newer entry that conflicts with origin/main on its own may need an older entry of the bisect: it is
        not sent back, as a conflict in a round would be, but waits for the older half."""
        worker = mq.Worker(mq.Queue(self.repo))
        beside = mq.Beside(worker)
        entry = {"id": "x"}
        with patch.object(mq.Queue, "settle") as settle:
            beside.left_out(entry, mq.CONFLICT, why="conflicts")
            settle.assert_not_called()
            beside.left_out(entry, mq.LANDED, why="held")
            settle.assert_called_once()
        self.assertEqual(beside.unreachable, [entry])
        self.assertEqual(beside.checkout.name, f"{self.repo.name}{mq.BESIDE_SUFFIX}")


class Fewest(unittest.TestCase):
    """mq.fewest, the greedy search for the fewest entries that still fail together (Worker.together)."""
    @staticmethod
    def search(names, failing, unknown=()):
        """fewest over names, a subset failing when it holds every name of one of failing, a set of sets; a subset
        named in unknown has no verdict (None). Returns the result and the subsets probed, each once."""
        probed = []
        def fails(subset):
            key = frozenset(entry["id"] for entry in subset)
            probed.append(key)
            if key in unknown: return False
            return any(group <= key for group in failing)
        entries = [{"id": name} for name in names]
        return [entry["id"] for entry in mq.fewest(entries, fails)], probed

    def test_a_pair_needs_only_the_halves_known(self):
        found, probed = self.search("ab", [{"a", "b"}])
        self.assertEqual(found, ["a", "b"])
        self.assertEqual(probed, [frozenset("b"), frozenset("a")])

    def test_the_pair_inside_a_larger_set_is_found_and_each_left_is_needed(self):
        for failing in ({"b", "g"}, {"a", "h"}, {"d", "e"}, {"c", "e", "f"}):
            with self.subTest(failing=failing):
                found, _ = self.search("abcdefgh", [failing])
                self.assertEqual(set(found), failing)
                self.assertEqual(found, sorted(found))

    def test_of_two_groups_that_fail_one_is_kept_whole(self):
        found, _ = self.search("abcdef", [{"a", "d"}, {"c", "f"}])
        self.assertIn(set(found), ({"a", "d"}, {"c", "f"}))

    def test_an_entry_whose_removal_cannot_be_probed_is_kept(self):
        found, _ = self.search("abc", [{"a", "c"}], unknown={frozenset("ac")})
        self.assertEqual(found, ["a", "b", "c"])


class FailsTogetherWords(unittest.TestCase):
    def test_one_partner_and_several(self):
        one = mq.together_words([{"id": "p", "tip": "1" * 40}])
        self.assertIn(f"together with p at {'1' * 40}, though each passes alone", one)
        self.assertIn("that entry came back too. Rebase onto its commit", one)
        several = mq.together_words([{"id": "p", "tip": "1" * 40}, {"id": "q", "tip": "2" * 40}])
        self.assertIn(f"together with p at {'1' * 40}, q at {'2' * 40}", several)
        self.assertIn("those entries came back too. Rebase onto their commits", several)


class PooledStack(Fixture):
    def setUp(self):
        super().setUp()
        self.roomy.stop()  # these read room as a stack does, from the readings each test gives

    def test_a_stack_tries_build_macs_other_than_the_one_running_the_batch(self):
        worker = mq.Worker(mq.Queue(self.repo))
        worker.lane_now = ("gate", time.time(), ())
        worker.environment = {}
        waiting = [{"id": "new", "state": mq.QUEUED}]
        config = {"lanes": {"gate": {"resource": "heavy"}}}
        for mac, where, excluded in [
            (mq.lane_wait.HERE, ("--offload-wait",), None),
            # Every Mac but the batch's, this Mac among them, waiting for one as any gate does.
            (mq.lane_wait.farm_mac("gate-03"), (), "gate-03"),
        ]:
            record = {"mac": mac, "kind": None, "pid": os.getpid(), "admitted": False}
            with self.subTest(mac=mac), farm_fixture.only("worker", "gate-03", "gate-04"), patch.object(worker.queue, "waiting", return_value=waiting), \
                    patch.object(mq.lane_wait, "current", return_value=record), \
                    patch.object(mq.remote, "capacity_there", return_value=ROOMY), \
                    patch.object(mq, "Stack") as stack:
                worker.stack(worker, config, ["gate"], "head", [], threading.Event(), set())
                stack.assert_not_called()
                record["admitted"] = True
                worker.stack(worker, config, ["gate"], "head", [], threading.Event(), set())
                runner = stack.call_args.args[1]
                self.assertEqual(stack.call_args.args[5], where)
                self.assertEqual(runner.environment.get(mq.remote.QUEUE_GATE_EXCLUDE), excluded)
            worker.pending = None

    def test_an_older_entry_blocks_adoption_of_a_disjoint_stack(self):
        older = {"id": "older", "state": mq.QUEUED}
        newer = {"id": "newer", "state": mq.TESTING}
        worker = mq.Worker(mq.Queue(self.repo))
        stack = mq.Stack(worker, Mock(), [newer], "base", ["gate"], (), parallel_config={"lanes": {}})
        self.assertEqual(stack.stale([older, newer]), "an entry ahead of the disjoint stack still waits")
        self.assertIsNone(stack.stale([newer, older]))

    def test_an_isolation_stack_uses_main_and_leaves_every_suspect_to_the_bisect(self):
        worker = mq.Worker(mq.Queue(self.repo))
        worker.suspects = 2
        worker.lane_now = ("gate", time.time(), ())
        waiting = [{"id": "older", "state": mq.TESTING}, {"id": "newer", "state": mq.QUEUED},
                   {"id": "fresh", "state": mq.QUEUED}]
        config = {"lanes": {"gate": {"resource": "heavy"}}}
        for mac, where, excluded in [
            (mq.lane_wait.HERE, ("--offload-only",), None),
            (mq.lane_wait.farm_mac("worker"), ("--if-free",), "worker"),
        ]:
            record = {"mac": mac, "kind": None, "pid": os.getpid(), "admitted": True}
            with self.subTest(mac=mac), farm_fixture.only("worker"), \
                    patch.object(worker.queue, "waiting", return_value=waiting), \
                    patch.object(mq.lane_wait, "current", return_value=record), \
                    patch.object(mq.remote, "capacity_there", return_value=ROOMY), \
                    patch.object(mq.offload_host, "capacity", return_value=ROOMY), patch.object(mq, "Stack") as stack:
                worker.stack(worker, config, ["gate"], "base", waiting[:1], threading.Event(), set(), isolating=True)
                stack.assert_called_once()
                _, runner, entries, base, _lanes, options = stack.call_args.args
                self.assertEqual((entries, base, options), (waiting[2:], "base", where))
                self.assertEqual(runner.checkout, worker.queue.home / f"{self.repo.name}{mq.ISOLATION_STACK_SUFFIX}")
                self.assertEqual(stack.call_args.kwargs["below"], ())
                self.assertTrue(stack.call_args.kwargs["isolating"])
                self.assertEqual(runner.environment.get(mq.remote.QUEUE_GATE_EXCLUDE), excluded)
            worker.pending = None

    def test_a_paired_isolation_stack_leaves_both_halves_on_their_macs(self):
        worker = mq.Worker(mq.Queue(self.repo))
        worker.suspects = 2
        companion = Mock()
        waiting = [{"id": "older", "state": mq.TESTING}, {"id": "newer", "state": mq.TESTING},
                   {"id": "fresh", "state": mq.QUEUED}]
        workstation = {"mac": mq.HERE_MAC}
        occupied = {"mac": "occupied", "destination": "occupied"}
        # The occupied Mac was renamed after admitting its gate, and the spare now has its old name.
        renamed = (farm_fixture.mac("occupied", name="renamed"), farm_fixture.mac("spare", name="occupied"))
        for first, second, hosts, expected in [
            (workstation, occupied, ("occupied", "spare"), "spare"),
            (occupied, workstation, ("occupied", "spare"), "spare"),
            (workstation, occupied, renamed, "spare"),
            (workstation, occupied, ("occupied",), None),
            (workstation, {"mac": "occupied"}, ("occupied", "spare"), None),
            (workstation, {**occupied, "destination": "unknown"}, ("occupied", "spare"), None),
            (workstation, None, ("occupied", "spare"), None),
            (occupied, {"mac": "spare"}, ("occupied", "spare"), None),
        ]:
            with self.subTest(first=first, second=second, hosts=hosts), farm_fixture.only(*hosts), \
                    patch.object(worker.queue, "waiting", return_value=waiting), \
                    patch.object(worker, "admitted_record", side_effect=[first, second]), \
                    patch.object(mq.remote, "capacity_there", return_value=ROOMY) as capacity, \
                    patch.object(mq.offload_host, "capacity") as here, patch.object(mq, "Stack") as stack:
                worker.stack(worker, {"lanes": {"gate": {"resource": "heavy"}}}, ["gate"], "base",
                             waiting[:2], threading.Event(), set(), isolating=True, companion=companion)
                here.assert_not_called()
                if expected is None:
                    stack.assert_not_called()
                    capacity.assert_not_called()
                else:
                    capacity.assert_called_once_with(expected)
                    stack.assert_called_once()
                    _, runner, entries, base, _lanes, options = stack.call_args.args
                    self.assertEqual((entries, base, options), (waiting[2:], "base", ("--offload-only",)))
                    self.assertEqual(runner.environment[mq.remote.QUEUE_GATE_EXCLUDE], "occupied")
                    self.assertEqual(runner.checkout, worker.queue.home / f"{self.repo.name}{mq.ISOLATION_STACK_SUFFIX}")
                    self.assertTrue(stack.call_args.kwargs["isolating"])
                worker.pending = None

    def test_a_pair_on_remote_macs_scopes_the_stack_to_the_remaining_farm_and_this_mac(self):
        worker = mq.Worker(mq.Queue(self.repo))
        worker.suspects = 2
        companion = Mock(lane_now=("gate", time.time(), ()), checkout=self.repo / "paired")
        worker.lane_now = ("gate", time.time(), ())
        waiting = [{"id": "older", "state": mq.TESTING}, {"id": "newer", "state": mq.TESTING},
                   {"id": "fresh", "state": mq.QUEUED}]
        active = ("occupied-1", "occupied-2", "spare")
        # The admitted name no longer matches the farm. The relay's destination still identifies its Mac.
        first = {"mac": "renamed", "destination": "occupied-1", "pid": os.getpid(), "admitted": True}
        second = {"mac": "busy", "destination": "occupied-2", "pid": os.getpid(), "admitted": True}
        for hosts, update, eligible in [
            (active, {}, ("spare",)),
            (active[:2], {}, ()),
            (active, {"destination": None}, None),
            (active, {"destination": "occupied-1"}, None),
            (active, {"destination": "not-registered"}, None),
            (active, {"admitted": False}, None),
        ]:
            with self.subTest(hosts=hosts, update=update), farm_fixture.only(*hosts), \
                    patch.object(worker.queue, "waiting", return_value=waiting), \
                    patch.object(mq.lane_wait, "current", side_effect=[first, {**second, **update}]), \
                    patch.object(mq.remote, "capacity_there", return_value=ROOMY) as capacity, \
                    patch.object(mq.offload_host, "capacity", return_value=ROOMY) as here, \
                    patch.object(mq, "Stack") as stack:
                worker.stack(worker, {"lanes": {"gate": {"resource": "heavy"}}}, ["gate"], "base",
                             waiting[:2], threading.Event(), set(), isolating=True, companion=companion)
                if eligible is None:
                    stack.assert_not_called()
                    capacity.assert_not_called()
                    here.assert_not_called()
                else:
                    stack.assert_called_once()
                    where = stack.call_args.args[5]
                    self.assertEqual(where[:2], ("--if-free", mq.remote.GATE_OFFER_HOSTS))
                    self.assertEqual(json.loads(where[2]), list(eligible))
                    if eligible:
                        capacity.assert_called_once_with("spare")
                        here.assert_not_called()
                    else:
                        capacity.assert_not_called()
                        here.assert_called_once_with()
            worker.pending = None

    def test_paired_joint_probes_start_a_spare_stack_that_lands_on_unchanged_main(self):
        self.commit("left", "left"); self.commit("right", "right"); self.commit("later", "later")
        left, right, later = self.add("left", "right", "later")
        suspects = [self.state(left), self.state(right)]
        worker = mq.Worker(mq.Queue(self.repo))
        worker.queue.logs.mkdir(parents=True, exist_ok=True)
        worker.queue.mark(suspects, mq.TESTING)
        worker.limit, worker.suspects = 1, 2
        base = mq.text(self.repo, "rev-parse", mq.MAIN)
        joint = mq.Joint(worker, self.config(), base, ["gate"], suspects, stack_on=base)
        placements = {joint.runners[0].checkout: (mq.HERE_MAC, None), worker.checkout: ("peer", "peer")}
        done, stack_offers = threading.Event(), []
        run_command, start_stack = mq.processes.run, mq.Stack.begin

        def gate(command, **options):
            if command[:3] != ["python3", "scripts/qk", "run"] or command[-1] != "gate":
                return run_command(command, **options)
            checkout, log = options["cwd"], options["log_path"]
            log.write_text("passed\n")
            if checkout.name.endswith(mq.ISOLATION_STACK_SUFFIX):
                stack_offers.append((command[3:-1], options["env"].get(mq.remote.QUEUE_GATE_EXCLUDE)))
            else:
                mac, destination = placements[checkout]
                path = mq.lane_wait.path_of(checkout, "gate")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"schemaVersion": mq.lane_wait.SCHEMA, "kind": None, "mac": mac,
                                            "destination": destination, "pid": os.getpid(), "admitted": True,
                                            "written": time.time()}))
                self.assertTrue(done.wait(stretched(20)), "the paired probes did not start a spare stack")
            return 0

        def start(stack):
            started = start_stack(stack)
            if started:
                stack.thread.join(stretched(10))
                if stack.done(): done.set()
            return started

        with farm_fixture.only("peer", "spare"), patch.object(mq, "STACK_POLL", 0.02), \
                patch.object(mq.remote, "capacity_there", return_value=ROOMY) as room, \
                patch.object(mq.processes, "run", side_effect=gate), patch.object(mq.Stack, "begin", start):
            joint.learn([[entry] for entry in suspects])
            self.assertEqual((joint.probes, joint.paired), (2, 1))
            self.assertEqual(stack_offers, [(["--offload-only"], "peer")])
            room.assert_called_once_with("spare")
            self.assertEqual(worker.pending.base, base)
            self.assertEqual([entry["id"] for entry in worker.pending.entries], [later])
            for entry in suspects: worker.queue.settle(entry, mq.FAILED)
            worker.limit = None
            worker.after_isolation_stack()
            self.assertIsNotNone(worker.stacked)
            self.assertTrue(worker.round())
        self.assertEqual((self.state(later)["state"], self.state(later)["gatedOn"]), (mq.LANDED, base))
        self.assertEqual(len(stack_offers), 1)

    def test_a_scoped_stack_treats_old_launcher_refusal_as_no_verdict_but_keeps_a_lane_failure(self):
        worker = mq.Worker(mq.Queue(self.repo))
        worker.checkout = self.repo
        worker.queue.logs.mkdir(parents=True, exist_ok=True)
        where = ("--if-free", mq.remote.GATE_OFFER_HOSTS, "[]")
        receipt = worker.checkout / ".build/queuekeeper/gate/source.json"
        receipt.parent.mkdir(parents=True, exist_ok=True)
        for reached, expected in [(False, mq.resources.BUSY), (True, 2)]:
            def run_lane(command, *, log_path, **_):
                self.assertIn(mq.remote.GATE_OFFER_HOSTS, command)
                log_path.write_text("lane failed" if reached else "unrecognized arguments")
                if reached: receipt.write_text('{"ranOn": "this Mac"}')
                return 2
            with self.subTest(reached=reached), patch.object(mq.processes, "run", side_effect=run_lane):
                status, _ = worker.gate(["gate"], "scoped", where=where, quick=set())
                self.assertEqual(status, expected)

    def test_a_finished_isolation_stack_can_only_be_adopted_on_the_same_base_with_nothing_older(self):
        worker = mq.Worker(mq.Queue(self.repo))
        base = mq.text(self.repo, "rev-parse", mq.MAIN)
        fresh = {"id": "new", "state": mq.QUEUED}
        for limit, waiting, stacked_base, kept in [
            (1, [fresh], base, False),
            (None, [{"id": "older", "state": mq.QUEUED}, fresh], base, False),
            (None, [fresh], "old-base", False),
            (None, [{**fresh, "state": mq.TESTING}], base, True),
        ]:
            with self.subTest(limit=limit, waiting=waiting, stacked_base=stacked_base), \
                    patch.object(worker.queue, "waiting", return_value=waiting):
                stack = Mock(entries=[fresh], base=stacked_base)
                stack.void.return_value = stack.stale.return_value = None
                worker.limit, worker.pending, worker.stacked = limit, stack, None
                worker.after_isolation_stack()
                self.assertIsNone(worker.pending)
                self.assertIs(worker.stacked, stack if kept else None)
                self.assertEqual(stack.drop.call_count, 0 if kept else 1)

    def test_a_kept_isolation_stack_is_discarded_if_main_moves_before_the_next_round(self):
        worker = mq.Worker(mq.Queue(self.repo))
        base = mq.text(self.repo, "rev-parse", mq.MAIN)
        fresh = {"id": "new", "state": mq.TESTING}
        stack = Mock(entries=[fresh], paths={"code"}, base=base, isolating=True)
        stack.stale.return_value = None
        worker.stacked = stack
        moved = self.commit("README.md", "move-main", "# Updated\n")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        with patch.object(worker.queue, "waiting", return_value=[fresh]):
            self.assertTrue(worker.round())
        self.assertIsNone(worker.stacked)
        stack.drop.assert_called_once_with(f"origin/main is {moved[:12]}, not the tip {base[:12]} it was gated on")
        stack.wait.assert_not_called()

    def test_the_next_isolation_check_does_not_wait_for_the_stacks_verdict(self):
        worker = mq.Worker(mq.Queue(self.repo))
        stack, started = Mock(), threading.Event()
        stack.done.return_value = False

        def start(*args, **kwargs):
            worker.pending = stack
            started.set()

        def gate():
            self.assertTrue(started.wait(stretched(5)))
            return 1, None

        with patch.object(worker, "stack", side_effect=start), patch.object(worker, "docs_beside"), \
                patch.object(mq, "STACK_POLL", 0.01):
            self.assertEqual(worker.watched(worker, {}, ["gate"], "main", "bisect-tip", [], gate, isolating=True),
                             (1, None))
        self.assertIsNone(worker.pending)
        stack.drop.assert_called_once_with("the bisect's gate ended and its next checks take precedence")

    def stacked(self, mac, busy, said=None, clock=100):
        """(Stack's mock, the worker's log, its stack_retry_after) of one look at a stack, the batch admitted on mac,
        the farm worker, gate-03 and gate-04, and busy the farm Macs and this Mac (None) that have no room."""
        worker = mq.Worker(mq.Queue(self.repo))
        worker.lane_now = ("gate", time.time(), ())
        worker.environment = {}
        record = {"mac": mac, "kind": None, "pid": os.getpid(), "admitted": True}
        read = []
        def there(host):
            read.append(host)
            if host == "gate-04" and "gate-04" in busy: raise mq.remote.Unavailable("gate-04 did not answer")
            return CROWDED if host in busy else ROOMY
        with farm_fixture.only("worker", "gate-03", "gate-04"), \
                patch.object(worker.queue, "waiting", return_value=[{"id": "new", "state": mq.QUEUED}]), \
                patch.object(mq.lane_wait, "current", return_value=record), \
                patch.object(mq.remote, "capacity_there", side_effect=there), \
                patch.object(mq.offload_host, "capacity", return_value=CROWDED if None in busy else ROOMY), \
                patch.object(mq.time, "monotonic", return_value=clock), \
                patch.object(mq, "Stack") as stack, contextlib.redirect_stdout(io.StringIO()) as log:
            worker.stack(worker, {"lanes": {"gate": {"resource": "heavy"}}}, ["gate"], "head", [], threading.Event(),
                         set() if said is None else said)
        return stack, log.getvalue(), worker.stack_retry_after, read

    def test_a_stack_waits_without_integrating_while_every_mac_it_may_go_to_is_busy(self):
        """Most stacked gates used to integrate, wait and be declined (exit 75) while the farm was busy: none starts
        now unless a Mac it may go to has room, and the next look waits STACK_ADMISSION_BACKOFF, as after a decline."""
        said = set()
        stack, log, after, read = self.stacked(mq.lane_wait.farm_mac("gate-03"), {"worker", "gate-04", None}, said)
        stack.assert_not_called()
        self.assertEqual(after, 100 + mq.STACK_ADMISSION_BACKOFF)
        # The batch's Mac is never read; this Mac is, as the stack may go there.
        self.assertEqual(read, ["worker", "gate-04"])
        self.assertIn("the entries behind the batch wait, since no Mac that may take them has spare capacity now", log)
        # Admitted work runs on each, over its CPU limit, which the old test of the CPU alone could miss.
        self.assertIn("worker is busy (CPU 98% busy, at or above its HEAVY_BUSY_LIMIT=90%) and admitted work runs "
                      "there, so it takes no more", log)
        self.assertIn("gate-04's capacity cannot be read: gate-04 did not answer", log)
        self.assertIn("this Mac is busy (CPU 98% busy", log)
        # Said once while it lasts.
        _, again, _, _ = self.stacked(mq.lane_wait.farm_mac("gate-03"), {"worker", "gate-04", None}, said)
        self.assertEqual(again, "")

    def test_a_stack_kept_off_this_mac_ignores_this_macs_room(self):
        stack, _, after, read = self.stacked(mq.lane_wait.HERE, {"worker", "gate-03", "gate-04"})
        stack.assert_not_called()
        self.assertEqual(read, ["worker", "gate-03", "gate-04"])
        self.assertEqual(after, 100 + mq.STACK_ADMISSION_BACKOFF)

    def test_a_stack_starts_when_one_mac_it_may_go_to_has_room(self):
        """Negative control: one Mac with room, here this Mac or gate-04, is enough."""
        for busy in ({"worker", "gate-04"}, {"worker", None}):
            with self.subTest(busy=busy):
                said = {mq.STACK_ROOMLESS}
                stack, _, after, _ = self.stacked(mq.lane_wait.farm_mac("gate-03"), busy, said)
                stack.assert_called_once()
                stack.return_value.begin.assert_called_once()
                self.assertEqual(after, 0)
                self.assertNotIn(mq.STACK_ROOMLESS, said)


class Stacked(Fixture):
    """Entries that arrive while a batch gates gate stacked on its tip, on another Mac, and land once it has,
    without a gate of their own; a batch that does not land throws that gate away. Both
    run on this Mac here, as in BothHalves."""
    PATIENCE = 600  # seconds a step may take before the test gives up on it, which only a regression uses
    EVERY_RUN = range(1, 6)  # more gates than any of these rounds starts

    def setUp(self):
        super().setUp()
        for name, value in (("apart", BOTH_HERE), ("BESIDE_POLL", 0.02), ("offerable", lambda config, lanes: None),
                            ("STACK_POLL", 0.1)):
            patcher = patch.object(mq, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        starting = patch.object(mq.Queue, "start")
        starting.start()
        self.addCleanup(starting.stop)

    def release(self, runs):
        """The lanes of these gates, counted from 1 in the order they started, may end (hold, in LANE)."""
        for number in runs: Path(f"{self.counter}.release.{number}").touch()

    def worked(self, branch, then, *more, checked=True, ends=EVERY_RUN, after=1):
        """The log of a worker whose gate numbered after holds until branch has arrived, as a session's qk land adds
        it, unchecked with no trial integration, as when the batch ahead changes after it (Fixture.add), and then(log)
        is true: only then may the gates numbered in ends finish. No wall-clock wait decides what the round sees, so
        a stalled host only makes it slower; PATIENCE ends what a regression would hold."""
        failures, finished = [], threading.Event()
        def until(happened, what):
            deadline = time.monotonic() + stretched(self.PATIENCE)
            while not happened():
                if finished.is_set(): raise AssertionError(f"the round ended before {what}")
                if time.monotonic() > deadline: raise AssertionError(f"no {what} within {self.PATIENCE}s, stretched")
                time.sleep(0.02)
        def drive():
            try:
                until(lambda: self.gates() >= after, f"gate {after}'s lane started")
                with patch.object(mq, "check") if not checked else contextlib.nullcontext():
                    mq.add(self.repo, branch)
                until(lambda: then(said.getvalue()), f"sign that the worker had looked at {branch}")
                self.release(ends)
                until(finished.is_set, "end of the round")
            except Exception as failure: failures.append(failure)
            finally: self.release(self.EVERY_RUN)  # so that a failing round ends too, with its log
        with contextlib.redirect_stdout(io.StringIO()) as said, contextlib.ExitStack() as stack:
            for context in more: stack.enter_context(context)
            driver = threading.Thread(target=drive, name="driver", daemon=True)
            driver.start()
            try: status = self.work()
            finally:
                finished.set()
                driver.join()
        if failures: raise failures[0]
        self.assertEqual(status, 0, said.getvalue())
        return said.getvalue()

    def stacked_started(self, log):
        """The stacked gate's lane runs: the batch's and its own have started."""
        return self.gates() >= 2

    def added(self, branch):
        return next(entry for entry in mq.Queue(self.repo).all() if entry["branch"] == branch)

    def pieces(self, *, broken=False):
        """A piece that edits two neighboring lines and holds its gate, and a later one built on it, which the queue
        would conflict with if it applied those commits again (vocaro/queuekeeper#644)."""
        def edit(name, content):
            (self.repo / name).write_text(content)
            run(self.repo, "git", "add", name)
            run(self.repo, "git", "commit", "-qm", f"Edit {name} to {content!r}")
        self.commit("lines", "start", "one\ntwo\nthree\n")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("lines", "one", "1\ntwo\nthree\n")
        edit("lines", "1\n2\nthree\n")
        edit("hold", "x")
        if broken: edit("bad", "x")
        self.commit("more", "two", start="one")
        return self.add("one")[0]

    def test_a_branch_built_on_the_batch_gates_stacked_and_lands(self):
        first = self.pieces()
        log = self.worked("two", self.stacked_started)
        second = self.added("two")
        self.assertEqual([self.state(first)["state"], second["state"]], ["landed"] * 2, log)
        self.assertIn("that arrived during the gate", log)
        self.assertEqual(self.gates(), 2, log)
        self.assertIn("more", self.main_files())

    def test_a_branch_built_on_an_entry_withdrawn_during_the_gate_comes_back(self):
        first = self.pieces()
        def withdrawn(log):
            if not self.stacked_started(log): return False
            if self.state(first)["state"] != "removed": mq.remove(mq.Queue(self.repo), first, quiet=True)
            return self.added("two")["state"] == "conflict"
        log = self.worked("two", withdrawn)
        self.assertIn(f"of {first}, which was removed from the queue", self.added("two")["why"], log)
        self.assertNotIn("more", self.main_files())

    def test_a_branch_built_on_a_batch_that_fails_its_stacked_gate_comes_back(self):
        first = self.pieces(broken=True)
        log = self.worked("two", self.stacked_started)
        self.assertEqual([self.state(first)["state"], self.added("two")["state"]], ["failed", "conflict"], log)
        self.assertIn(f"of {first}, which failed and was sent back", self.added("two")["why"])
        self.assertNotIn("more", self.main_files())

    def test_stack_waits_for_the_final_lanes_admission_before_choosing_the_other_mac(self):
        self.commit("a", "a"); self.commit("b", "b")
        first, second = self.add("a", "b")
        worker = mq.Worker(mq.Queue(self.repo))
        lanes = ["check", "gate"]
        args = (worker, self.config(), lanes, self.state(first)["tip"], [self.state(first)], threading.Event(), set())
        waits = mq.lane_wait
        check = waits.path_of(worker.checkout, "check")
        gate = waits.path_of(worker.checkout, "gate")
        with (patch.object(mq, "apart", APART), farm_fixture.only("worker"),
              patch.object(mq, "Stack") as stack,
              patch.dict(os.environ, {waits.VARIABLE: str(check)})):
            worker.stack(*args)
            stack.assert_not_called()
            worker.lane_now = ("check", time.time(), ())
            waits.running()
            worker.stack(*args)
            stack.assert_not_called()

            worker.lane_now = ("gate", time.time(), ())
            os.environ[waits.VARIABLE] = str(gate)
            waits.sent("worker")
            worker.stack(*args)
            stack.assert_not_called()
            waits.relayed(b'{"kind":"admission","reason":"busy"}', "worker")
            worker.stack(*args)
            stack.assert_not_called()
            waits.relayed(b"null", "worker")
            worker.stack(*args)
            stack.assert_not_called()
            waits.relayed(b'{"kind":null,"admitted":true}', "worker")
            worker.stack(*args)
            stack.assert_called_once()
            # The batch gates on the farm's one other Mac: the stacked gate is offered to every Mac but that one,
            # which leaves this Mac, where it waits as any gate does. Until vocaro/queuekeeper#211 it ran with --here.
            self.assertEqual(stack.call_args.args[-1], ())
            self.assertEqual(stack.call_args.args[1].environment.get(mq.remote.QUEUE_GATE_EXCLUDE), "worker")
            self.assertEqual(stack.call_args.kwargs["said_where"],
                             f"on a Mac other than {waits.farm_mac('worker')}, which gates the batch below them")
            self.assertEqual([entry["id"] for entry in stack.call_args.args[2]], [second])

            worker.pending = None
            stack.reset_mock()
            waits.running()
            worker.stack(*args)
            stack.assert_called_once()
            self.assertEqual(stack.call_args.args[-1], ("--offload-wait",))
            self.assertIsNone(stack.call_args.args[1].environment.get(mq.remote.QUEUE_GATE_EXCLUDE))

    def test_an_entry_that_arrives_during_a_gate_lands_on_its_gate_stacked_on_the_batch(self):
        self.commit("hold", "a"); self.commit("b", "b")
        [first] = self.add("a")
        log = self.worked("b", self.stacked_started)
        b = self.added("b")
        self.assertEqual((self.state(first)["state"], b["state"]), ("landed", "landed"), log)
        self.assertEqual(self.gates(), 2, log)
        self.assertIn("that arrived during the gate", log)
        self.assertIn("goes on as the next round, as that is origin/main now", log)
        self.assertIn("whose gate began on top of the batch that just landed", log)
        # b went on top of a, and its gate was of exactly that commit.
        self.assertEqual(run(self.repo, "git", "rev-parse", f"{b['landedAs']}^"), self.state(first)["landedAs"])
        self.assertEqual(b["gatedOn"], self.state(first)["landedAs"])
        self.assertLessEqual({"hold", "b"}, self.main_files())

    def test_a_stack_beside_a_serial_bisect_can_land_after_the_last_suspect_is_sent_back(self):
        self.commit("bad-a", "a")
        (self.repo / "hold").touch()
        run(self.repo, "git", "add", "hold")
        run(self.repo, "git", "commit", "-qm", "Hold the suspect gate until the stack finishes")
        self.commit("b", "b")
        [first] = self.add("a")
        base = mq.text(self.repo, "rev-parse", mq.MAIN)
        worker = mq.Worker(mq.Queue(self.repo))
        worker.limit = worker.suspects = 1

        def work():
            self.assertTrue(worker.round())
            self.assertIsNotNone(worker.stacked, "the stack should be ready after the last suspect fails")
            self.assertTrue(worker.round())
            return 0

        with patch.object(self, "work", side_effect=work):
            log = self.worked("b", lambda _log: worker.pending is not None and worker.pending.done())
        b = self.added("b")
        self.assertEqual((self.state(first)["state"], b["state"]), (mq.FAILED, mq.LANDED), log)
        self.assertEqual((self.gates(), b["gatedOn"]), (2, base), log)
        self.assertIn("whose gate began while the prior batch was being isolated", log)
        self.assertIn("b", self.main_files())
        self.assertNotIn("hold", self.main_files())

    def test_a_stack_beside_a_joint_failure_probe_can_land_after_both_suspects_are_sent_back(self):
        self.commit("left", "left")
        (self.repo / "hold").touch()
        run(self.repo, "git", "add", "hold")
        run(self.repo, "git", "commit", "-qm", "Hold the joint probe until the stack finishes")
        self.commit("right", "right")
        self.commit("later", "later")
        suspects = self.add("left", "right")
        base = mq.text(self.repo, "rev-parse", mq.MAIN)
        worker = mq.Worker(mq.Queue(self.repo))
        worker.limit, worker.suspects = 1, 2
        self.release((1, 2))  # only the probe, after both halves pass, waits for the stack

        def work():
            self.assertTrue(worker.round())
            self.assertIsNotNone(worker.stacked, "the stack should be ready after the joint search")
            self.assertTrue(worker.round())
            return 0

        with patch.object(self, "work", side_effect=work):
            log = self.worked("later", lambda _log: worker.pending is not None and worker.pending.done(), after=3)
        later = self.added("later")
        self.assertEqual([self.state(entry)["state"] for entry in suspects], [mq.FAILED, mq.FAILED], log)
        self.assertEqual((later["state"], later["gatedOn"], self.gates()), (mq.LANDED, base, 4), log)
        self.assertIn("whose gate began while the prior batch was being isolated", log)
        self.assertIn("later", self.main_files())
        self.assertTrue({"left", "right", "hold"}.isdisjoint(self.main_files()))

    def test_a_stacked_gate_lands_what_arrived_before_the_queue_closed_and_a_later_entry_is_refused(self):
        """vocaro/queuekeeper#32: closing the queue while a stacked gate runs leaves that gate and its entry as they
        were, and refuses what arrives after."""
        self.commit("hold", "a"); self.commit("b", "b"); self.commit("c", "c")
        [first] = self.add("a")
        queue, refused = mq.Queue(self.repo), []
        def closed_once_stacked(log):
            if not self.stacked_started(log): return False
            if queue.close("a host goes away", "the maintenance session") is None:
                with self.assertRaises(mq.Refused) as caught, contextlib.redirect_stderr(io.StringIO()):
                    mq.add(self.repo, "c")
                refused.append(str(caught.exception))
            return True
        log = self.worked("b", closed_once_stacked)
        b = self.added("b")
        self.assertEqual((self.state(first)["state"], b["state"]), ("landed", "landed"), log)
        self.assertEqual(self.gates(), 2, log)
        self.assertEqual(b["gatedOn"], self.state(first)["landedAs"])
        self.assertEqual(len(refused), 1, refused)
        self.assertIn("closed to new entries by the maintenance session", refused[0])
        self.assertEqual([entry["branch"] for entry in queue.all()], ["a", "b"])
        self.assertTrue(queue.closed())

    def test_a_docs_entry_that_arrives_during_a_code_gate_lands_beside_it_on_the_docs_lanes(self):
        """historical issue 394: a docs-only entry that arrives while a code batch gates lands beside the gate, on the
        docs lanes, and the batch's pass carries over the document main gained. The old worker stacked it on the
        batch's tip and gated it with every lane."""
        self.commit("hold", "a"); self.commit("doc/guide.md", "guide", "# Guide\n")
        [first] = self.add("a")
        # The old worker's sign, a stacked gate starting, ends the wait too, so that it fails rather than waits.
        log = self.worked("guide", lambda log: "docs beside the gate: pushed" in log or self.stacked_started(log))
        guide = self.added("guide")
        self.assertEqual((self.state(first)["state"], guide["state"]), ("landed", "landed"), log)
        self.assertEqual(self.gates(), 1, log)
        self.assertEqual(guide["docsOnly"], ["docs"], log)
        self.assertNotIn("gatedOn", guide)
        self.assertNotIn("that arrived during the gate", log)
        self.assertIn("carried the result over 1 file(s) on main: doc/guide.md", log)
        # The document landed first, and the batch on top of it.
        self.assertEqual(run(self.repo, "git", "rev-parse", f"{self.state(first)['landedAs']}^"), guide["landedAs"])
        self.assertLessEqual({"hold", "doc"}, self.main_files())

    def test_a_docs_entry_with_a_named_check_waits_for_a_running_code_gate(self):
        config = self.config()
        named = self.base / "named-runs"
        named_status = self.base / "named-status"
        named_status.write_text("0")  # Count the named check without holding it on the code gate's marker.
        config["lanes"]["named"] = {"command": ["python3", "lane.py", str(named), str(named_status)]}
        config["queue"]["unread"]["paths"]["README.md"] = {"why": "the named check reads it", "lanes": ["named"]}
        self.publish(config, "Name a check for the README")
        self.commit("hold", "a")
        self.commit("README.md", "guide", "# Guide\n")
        [first] = self.add("a")
        looked = threading.Event()
        docs_beside = mq.Worker.docs_beside

        def look(worker, config, applied):
            saw_guide = any(entry["branch"] == "guide" for entry in worker.queue.all())
            docs_beside(worker, config, applied)
            if saw_guide:
                looked.set()

        log = self.worked("guide", lambda _: looked.is_set(), patch.object(mq.Worker, "docs_beside", look))
        code, guide = self.state(first), self.added("guide")
        self.assertEqual((code["state"], guide["state"]), ("landed", "landed"), log)
        self.assertEqual(self.gates(), 1, log)
        self.assertEqual(guide["docsOnly"], ["docs", "named"], log)
        self.assertEqual(len(named.read_text()), 1)
        self.assertNotIn("gatedOn", guide)
        self.assertEqual(run(self.repo, "git", "rev-parse", f"{guide['landedAs']}^"), code["landedAs"])

    def test_a_docs_entry_lands_beside_the_gate_of_an_entry_put_first(self):
        """An entry qk land --front put on its own stacks nothing behind it, but a docs entry that arrives during its
        gate still lands beside it: the old worker gated such an entry with no watch, so the docs entry waited it out."""
        self.commit("hold", "a"); self.commit("doc/guide.md", "guide", "# Guide\n")
        with patch.object(mq.Queue, "start"), patch("builtins.print"): mq.add(self.repo, "a", front=True)
        first = self.added("a")["id"]
        # The old worker gives no sign while the gate holds: a bound, far beyond what the landing beside it takes, ends
        # the wait, so that it fails rather than waits.
        deadline = []
        def then(log):
            deadline[:] = deadline or [time.monotonic() + stretched(120)]
            return "docs beside the gate: pushed" in log or time.monotonic() > deadline[0]
        log = self.worked("guide", then)
        guide = self.added("guide")
        self.assertEqual((self.state(first)["state"], guide["state"]), ("landed", "landed"), log)
        self.assertEqual(guide["docsOnly"], ["docs"], log)
        self.assertEqual(self.gates(), 1, log)
        self.assertNotIn("that arrived during the gate", log)
        self.assertIn("carried the result over 1 file(s) on main: doc/guide.md", log)

    def test_a_stacked_gate_goes_on_over_a_document_landed_beside_the_gate_below_it(self):
        """A code entry stacked on the batch, and then a docs entry landed beside the gate: the batch carries its
        result over the document, and so does the stacked gate, which lands with no gate of its own."""
        self.commit("hold", "a"); self.commit("b", "b"); self.commit("doc/guide.md", "guide", "# Guide\n")
        [first] = self.add("a")
        added = []
        def then(log):
            if not self.stacked_started(log): return False
            if not added:
                with patch.object(mq, "check"): mq.add(self.repo, "guide")
                added.append(True)
            return "docs beside the gate: pushed" in log
        log = self.worked("b", then)
        b, guide = self.added("b"), self.added("guide")
        self.assertEqual([self.state(first)["state"], b["state"], guide["state"]], ["landed"] * 3, log)
        self.assertEqual(self.gates(), 2, log)
        self.assertEqual(guide["docsOnly"], ["docs"], log)
        self.assertIn("as origin/main is that tip with documents its result carries over", log)
        self.assertEqual(log.count("carried the result over 1 file(s) on main: doc/guide.md"), 2, log)
        self.assertLessEqual({"hold", "b", "doc"}, self.main_files())

    def follow_landings(self):
        """Have the queue fast-forward its main checkout after a landing, as a project's does by default."""
        config = self.config()
        del config["queue"]["followLandings"]
        self.publish(config, "Follow landings")

    def stacked_ends(self):
        """What the journal records of each gate lane that ended in a stacked gate."""
        return [event["status"] for event in mq.events.read(mq.Queue(self.repo).directory, kinds=["gate.ended"])
                if event["role"] == "stacked" and event["lane"] == "gate"]

    def test_a_queue_that_follows_its_landings_adopts_a_stack_over_a_document_landed_beside_the_gate(self):
        """vocaro/queuekeeper#431: following the batch's landing left a list where the worker's `changed` method was,
        so deciding whether the stack's result carries over the document raised a TypeError, which ended the worker
        with no record of what became of the stack."""
        self.follow_landings()
        self.commit("hold", "a"); self.commit("b", "b"); self.commit("doc/guide.md", "guide", "# Guide\n")
        [first] = self.add("a")
        added = []
        def then(log):
            if not self.stacked_started(log): return False
            if not added:
                with patch.object(mq, "check"): mq.add(self.repo, "guide")
                added.append(True)
            return "docs beside the gate: pushed" in log
        log = self.worked("b", then)
        b = self.added("b")
        self.assertEqual([self.state(first)["state"], b["state"], self.added("guide")["state"]], ["landed"] * 3, log)
        self.assertEqual(self.gates(), 2, log)
        self.assertIn("as origin/main is that tip with documents its result carries over", log)
        self.assertEqual(log.count("carried the result over 1 file(s) on main: doc/guide.md"), 2, log)
        self.assertEqual(self.stacked_ends(), [0], log)

    def test_a_queue_that_follows_its_landings_drops_a_stack_that_changes_the_document_main_gained(self):
        """vocaro/queuekeeper#431, the other decision: the batch carries its result over a document on main that the
        stacked entry changes too, so the stack is thrown away, as recorded, and its entry gates again and lands."""
        self.follow_landings()
        lines = [f"{number}\n" for number in range(20)]
        self.commit("doc/guide.md", "start", "".join(lines))
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("hold", "a")
        self.commit("b", "b"); self.commit("doc/guide.md", "b", "".join([*lines, "b\n"]), start="b")
        moved = self.commit("doc/guide.md", "guide", "".join(["main\n", *lines]))
        run(self.repo, "git", "push", "-q", "origin", "guide")
        [first] = self.add("a")
        def then(log):
            if not self.stacked_started(log): return False
            # In the bare origin, so that no fetch of the worker's meets a lock on the clone's refs.
            run(self.origin, "git", "update-ref", "refs/heads/main", moved)
            return True
        log = self.worked("b", then, ends=(1, 3))  # the stacked gate's lane ends only by its cancel
        b = self.added("b")
        self.assertEqual((self.state(first)["state"], b["state"]), ("landed", "landed"), log)
        self.assertIn("carried the result over 1 file(s) on main: doc/guide.md", log)
        self.assertIn("is thrown away, since the batch below it did not land at the tip it was stacked on: queued "
                      "again", log)
        self.assertEqual(self.stacked_ends(), [mq.CANCELED], log)
        self.assertEqual([item["status"] for item in b["logs"] if item["lane"] == "gate"], [mq.CANCELED, 0], log)
        self.assertEqual(self.gates(), 3, log)

    def test_a_batch_that_fails_throws_away_the_gate_stacked_on_it(self):
        """The batch below fails: its stacked gate is canceled, and the entry gates again on main and lands."""
        self.commit("bad", "a", "x"); self.commit("hold", "a", start="a"); self.commit("b", "b")
        [first] = self.add("a")
        log = self.worked("b", self.stacked_started, ends=(1,))  # the stacked gate's lane ends only by its cancel
        self.assertEqual((self.state(first)["state"], self.added("b")["state"]), ("failed", "landed"), log)
        self.assertIn("is thrown away, since the batch below it did not land at the tip it was stacked on: queued "
                      "again", log)
        # Canceled, rather than run out on top of a's: its lane counts once it has started. It is recorded as
        # canceled, in b's logs and the journal, not as an unmeasured gate of an entry that then landed
        # (vocaro/queuekeeper#302).
        self.assertRegex(log, r"stacked: gate: canceled[^\n]*: Owned command was canceled")
        self.assertNotIn("unmeasured", log)
        self.assertEqual([item["status"] for item in self.added("b")["logs"] if item["lane"] == "gate"],
                         [mq.CANCELED, 0], log)
        ended = [event["status"] for event in mq.events.read(mq.Queue(self.repo).directory, kinds=["gate.ended"])]
        self.assertIn(mq.CANCELED, ended)
        self.assertNotIn(mq.lane_results.UNMEASURED, ended)
        self.assertEqual(self.gates(), 3, log)
        self.assertNotIn("hold", self.main_files())

    def test_a_lane_that_runs_only_here_stacks_nothing(self):
        """Negative control: with a lane that runs only on this Mac, the entry waits for the batch and gates on its
        own, as before."""
        self.commit("hold", "a"); self.commit("b", "b")
        [first] = self.add("a")
        why = "gate runs only on this Mac: the lane says: the fixture's reason"
        log = self.worked("b", lambda log: f"since {why}" in log,
                          patch.object(mq, "offerable", lambda config, lanes: why))
        self.assertEqual((self.state(first)["state"], self.added("b")["state"]), ("landed", "landed"), log)
        self.assertEqual(self.gates(), 2, log)
        self.assertEqual(log.count(f"the entries behind the batch wait for it, since {why}"), 1, log)
        self.assertNotIn("that arrived during the gate", log)

    def test_a_stacked_gate_the_farm_mac_declines_is_thrown_away_and_the_entry_gates_after(self):
        """Negative control: another Mac that cannot start it gives no verdict, which is thrown away, so the entry
        gates after the batch, as before."""
        self.commit("hold", "a"); self.commit("b", "b")
        [first] = self.add("a")
        declined_log = self.base / "declined-gate.log"
        def declined(worker, lanes, round_name, where=(), cancel=None):
            declined_log.write_text("nothing ran\n")
            return mq.resources.BUSY, declined_log
        log = self.worked("b", lambda log: "since it gave no verdict" in log,
                          patch.object(mq.Beside, "gate", declined),
                          patch.object(mq, "STACK_ADMISSION_BACKOFF", stretched(self.PATIENCE)))
        self.assertEqual((self.state(first)["state"], self.added("b")["state"]), ("landed", "landed"), log)
        self.assertEqual(self.gates(), 2, log)
        self.assertIn(f"is thrown away, since it gave no verdict (exit {mq.resources.BUSY}): queued again", log)
        self.assertNotIn("goes on as the next round", log)
        self.assertEqual(log.count("that arrived during the gate"), 1, log)
        self.assertIn(mq.STACK_ADMISSION_DECLINED, declined_log.read_text())

    def test_a_stacked_gate_is_offered_again_only_after_its_admission_backoff(self):
        self.commit("a", "a"); self.commit("b", "b")
        first, second = self.add("a", "b")
        worker = mq.Worker(mq.Queue(self.repo))
        dropped = []
        worker.pending = SimpleNamespace(done=lambda: True, void=lambda: "busy", not_admitted=lambda: True,
                                         drop=dropped.append)
        config, lanes, head = self.config(), ["gate"], self.state(first)["tip"]
        worker.lane_now = ("gate", time.time(), ())
        path = mq.lane_wait.path_of(worker.checkout, "gate")
        with patch.dict(os.environ, {mq.lane_wait.VARIABLE: str(path)}):
            mq.lane_wait.running()
        arguments = (worker, config, lanes, head, [self.state(first)], threading.Event(), set())
        with patch.object(mq.time, "monotonic", return_value=100) as clock, patch.object(mq, "Stack") as stack:
            worker.stack(*arguments)
            self.assertEqual(dropped, ["busy"])
            stack.assert_not_called()
            clock.return_value += mq.STACK_ADMISSION_BACKOFF - 1
            worker.stack(*arguments)
            stack.assert_not_called()
            clock.return_value += 1
            worker.stack(*arguments)
        stack.assert_called_once()
        self.assertEqual([entry["id"] for entry in stack.call_args.args[2]], [second])
        stack.return_value.begin.assert_called_once()

    def test_a_stacked_gate_admitted_on_retry_gives_the_verdict(self):
        self.commit("hold", "a"); self.commit("b", "b")
        [first] = self.add("a")
        attempts, gate = [], mq.Beside.gate
        def offer(worker, lanes, round_name, where=(), cancel=None):
            attempts.append(round_name)
            if len(attempts) == 1: return mq.resources.BUSY, None
            return gate(worker, lanes, round_name, where=where, cancel=cancel)
        # The preceding fixture checks the wait itself with a monotonic clock.
        log = self.worked("b", self.stacked_started, patch.object(mq, "STACK_ADMISSION_BACKOFF", 0),
                          patch.object(mq.Beside, "gate", offer))
        b = self.added("b")
        self.assertEqual((self.state(first)["state"], b["state"]), ("landed", "landed"), log)
        self.assertEqual(len(attempts), 2, log)
        self.assertEqual(self.gates(), 2, log)
        self.assertIn("whose gate began on top of the batch that just landed", log)
        self.assertEqual(b["gatedOn"], self.state(first)["landedAs"])

    def test_an_adopted_stack_refused_admission_is_gated_normally_without_holding(self):
        config = self.config()
        config["queue"]["noVerdictRuns"] = 1
        self.publish(config)
        self.commit("hold", "a"); self.commit("b", "b")
        [first] = self.add("a")
        offered, adopted = threading.Event(), threading.Event()
        begun = mq.Worker.begun
        def began(worker, *args, **kwargs):
            begun(worker, *args, **kwargs)
            if kwargs.get("adopted"): adopted.set()
        def declined(worker, lanes, round_name, where=(), cancel=None):
            offered.set()
            self.assertTrue(adopted.wait(stretched(self.PATIENCE)), "the batch never adopted the stacked gate")
            return mq.resources.BUSY, None
        log = self.worked("b", lambda _: offered.is_set(), patch.object(mq.Worker, "begun", began),
                          patch.object(mq.Beside, "gate", declined))
        self.assertEqual((self.state(first)["state"], self.added("b")["state"]), ("landed", "landed"), log)
        self.assertIn("whose gate began on top of the batch that just landed", log)
        self.assertEqual(self.gates(), 2, log)
        self.assertIsNone(mq.Queue(self.repo).held(), log)

    def test_an_entry_that_conflicts_with_the_batch_is_not_stacked_or_sent_back_by_it(self):
        """A stacked gate settles nothing: an entry that conflicts with the batch below waits, and its own round
        sends it back."""
        self.commit("same", "a", "a"); self.commit("hold", "a", start="a"); self.commit("same", "c", "c")
        [first] = self.add("a")
        log = self.worked("c", lambda log: "ahead of it, not with origin/main" in log, checked=False)
        c = self.added("c")
        self.assertEqual((self.state(first)["state"], c["state"]), ("landed", "conflict"), log)
        self.assertNotIn("that arrived during the gate", log)
        self.assertEqual(self.gates(), 1, log)
        # Its stacked look names the entry below it, which it conflicts with, not origin/main (#247).
        self.assertIn(f"stacked: {c['id']}: ", log)
        self.assertIn(f"conflicts with {first}, ahead of it, not with origin/main, in same: once it lands", log)
        self.assertNotIn(f"stacked: {c['id']}: {c['tip'][:12]} conflicts with origin/main", log)


class RemovedWhileTesting(Fixture):
    """`qk queue remove` of an entry whose gate runs stops that gate, by the cancel a thrown-away stacked gate's lanes
    end with, and what is left gates again; nothing stacks on a batch an entry of which has left (#247)."""
    SLOW = "60"  # seconds the gate of the removed entry would take, far past what the test waits

    def setUp(self):
        super().setUp()
        for name, value in (("apart", BOTH_HERE), ("BESIDE_POLL", 0.02), ("offerable", lambda config, lanes: None),
                            ("STACK_POLL", 0.1), ("REMOVAL_POLL", 0.1)):
            patcher = patch.object(mq, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        starting = patch.object(mq.Queue, "start")
        starting.start()
        self.addCleanup(starting.stop)
        # The removal lands on the gate lane these tests time: the fixture's project has no preflight lane ahead of it,
        # which a loaded Mac could stretch past the moment a test removes the entry.

    def remove(self, identifier):
        """Remove identifier as `qk queue remove` does from another process while the worker runs, whose lines
        go to the worker's log here, as stdout is one for both."""
        mq.remove(mq.Queue(self.repo), identifier)

    def arrive(self, branch):
        """Add branch as a session's qk land does, without its trial, as when the batch ahead changes after it."""
        with patch.object(mq, "check"): mq.add(self.repo, branch)
        return self.added(branch)["id"]

    def during(self, action, after=0.5):
        """action runs on its own thread after seconds of the first gate, as a session's commands do."""
        real, first = mq.Worker.gate, []
        def gate(worker, lanes, round_name, where=(), cancel=None):
            if not first:
                first.append(True)
                timer = threading.Timer(after, action)
                timer.start()
                self.addCleanup(timer.join)
            return real(worker, lanes, round_name, where, cancel)
        return patch.object(mq.Worker, "gate", gate)

    def added(self, branch):
        return next(entry for entry in mq.Queue(self.repo).all() if entry["branch"] == branch)

    def worked(self, *more):
        with contextlib.redirect_stdout(io.StringIO()) as said, contextlib.ExitStack() as stack:
            for context in more: stack.enter_context(context)
            began = time.monotonic()
            self.assertEqual(self.work(), 0)
        return said.getvalue(), time.monotonic() - began

    def test_removing_a_testing_entry_stops_its_gate_and_the_rest_lands(self):
        self.commit("slow", "a", self.SLOW); self.commit("b", "b")
        a, b = self.add("a", "b")
        run = mq.processes.run
        stop_times = []

        def observe_stop(command, *, cancel=None, **options):
            if not isinstance(cancel, mq.Removal) or a not in cancel.ids:
                return run(command, cancel=cancel, **options)
            is_set, removed = cancel.is_set, None

            def remove_once_running():
                nonlocal removed
                # The fixture writes the counter after the lane has started, before it sleeps.
                if removed is None and self.counter.exists():
                    self.remove(a)
                    removed = time.monotonic()
                return is_set()

            with patch.object(cancel, "is_set", remove_once_running):
                try:
                    return run(command, cancel=cancel, **options)
                except mq.processes.Canceled:
                    self.assertIsNotNone(removed)
                    stop_times.append(time.monotonic() - removed)
                    raise

        log, _ = self.worked(patch.object(mq.processes, "run", observe_stop))
        self.assertEqual(len(stop_times), 1, log)
        self.assertLess(stop_times[0], float(self.SLOW) / 2, log)
        self.assertEqual((self.state(a)["state"], self.state(b)["state"]), ("removed", "landed"), log)
        self.assertRegex(log, f"gate: stopped[^\\n]*, as {a} left the queue")
        self.assertIn(f"{a} left the queue, which stopped the gate: gating what is left", log)
        self.assertNotIn("unmeasured", log)
        self.assertNotIn("no verdict", log)
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertNotIn("slow", self.main_files())
        self.assertIn("b", self.main_files())
        # What `qk queue remove` said: the worker stops the gate, rather than letting it hold the queue.
        self.assertIn(f"removed {a}\n", log)
        self.assertIn(f"{a} was testing: the worker stops its gate within about 0.1s", log)

    def test_a_replacement_that_conflicts_only_with_the_removed_entry_is_not_stacked_on_it(self):
        """The case of #247: the replacement, based on origin/main, changes the removed entry's file. It stacks on
        nothing, is told it conflicts with the removed entry rather than origin/main, and lands once that entry's gate
        has stopped."""
        # a is removed once the stacker has looked at c and said it conflicts with a, while a's gate still runs: a
        # condition observed, not a time guessed. The stacker looks only once a's final lane
        # runs admitted (Worker.admitted_mac), and then makes its checkout and integrates c there, so the look comes
        # as late as the Mac's load makes it: on another Mac on 2026-11-12, 94 s after c arrived. a's gate
        # therefore holds (hold, in LANE) until the removal stops it, rather than sleeping a fixed time the look could
        # outlast, and the wait for the look has a bound stretched by the load, which only ends a failing run, with a
        # removed either way (vocaro/queuekeeper#31). What the removal is checked for is fixed: a's gate stops within
        # STOP of it. A run in which it does not is released after STOP, so that it ends, and fails.
        STOP = float(self.SLOW)
        self.commit("hold", "a"); self.commit("same", "a", "a", start="a"); self.commit("same", "c", "c")
        [a] = self.add("a")
        conflicted, stopped, looked, stops, real_say = threading.Event(), threading.Event(), [], [], mq.Worker.say
        def say(worker, words):
            real_say(worker, words)
            if words.startswith("stacked: ") and f" conflicts with {a}, ahead of it" in words: conflicted.set()
            if words.startswith("gate: stopped") and words.endswith(f", as {a} left the queue"): stopped.set()
        def replace():
            self.arrive("c")
            seen = conflicted.wait(stretched(2 * STOP))
            looked.append((seen, self.state(a)["state"]))
            removed = time.monotonic()
            self.remove(a)
            if stopped.wait(STOP): stops.append(time.monotonic() - removed)
            else: Path(f"{self.counter}.release.1").touch()  # a's gate, the first, ends, and the test fails
        log, took = self.worked(self.during(replace), patch.object(mq.Worker, "say", say))
        c = self.added("c")
        self.assertEqual(looked, [(True, mq.TESTING)], log)
        self.assertEqual(len(stops), 1, log)
        self.assertLess(stops[0], STOP, log)
        # The whole run, through its admissions and c's gate, only by a bound a loaded Mac stretches.
        self.assertLess(took, stretched(STOP), log)
        self.assertEqual((self.state(a)["state"], c["state"]), ("removed", "landed"), log)
        self.assertIn(f"stacked: {c['id']}: {c['tip'][:12]} conflicts with {a}, ahead of it, not with "
                      "origin/main, in same: once it lands, rebase onto origin/main and add it again", log)
        self.assertNotIn("conflicts with origin/main", log)
        self.assertNotIn("that arrived during the gate", log)
        self.assertRegex(log, f"gate: stopped[^\\n]*, as {a} left the queue")

    def test_removing_a_queued_entry_leaves_the_gate_running(self):
        """Negative control: removing an entry that waits behind the batch, not stacked on it, stops nothing; the
        batch lands, and remove says nothing of a gate."""
        self.commit("slow", "a", "2"); self.commit("b", "b")
        [a] = self.add("a")
        with patch.object(mq, "STACK_POLL", 30):  # b stays queued, not stacked
            log, _ = self.worked(self.during(lambda: self.remove(self.arrive("b")), after=0.3))
        b = self.added("b")
        self.assertEqual((self.state(a)["state"], b["state"]), ("landed", "removed"), log)
        self.assertIn(f"removed {b['id']}\n", log)
        self.assertNotIn("left the queue", log)
        self.assertNotIn("was testing", log)
        self.assertEqual(self.gates(), 1, log)

    def test_remove_says_what_becomes_of_a_testing_entrys_gate(self):
        """Its line after `removed ID`: only for an entry that was testing."""
        self.commit("a", "a"); self.commit("b", "b")
        a, b = self.add("a", "b")
        queue = mq.Queue(self.repo)
        queue.mark([{"id": a}], mq.TESTING)
        queue.record({"id": a}, stopsWhenRemoved=5)
        with contextlib.redirect_stdout(io.StringIO()) as said, patch.object(mq.Queue, "working", return_value=True):
            mq.remove(queue, a)
            mq.remove(queue, b)
        self.assertEqual(said.getvalue(), f"removed {a}\n{a} was testing: the worker stops its gate within about 5s, "
                         "on this Mac or the second, which frees its admission there, and gates the rest of its batch "
                         f"again\nremoved {b}\n")

    def test_what_remove_says_of_a_testing_entry(self):
        """A worker that records stopsWhenRemoved stops the gate; an older one lets it run on, which remove says,
        with how long it may hold the queue; and with no worker, no gate is left."""
        self.commit("a", "a")
        [a] = self.add("a")
        queue = mq.Queue(self.repo)
        entry = dict(queue.read(a), state=mq.TESTING)
        with patch.object(mq.Queue, "working", return_value=True):
            self.assertIn("stops its gate within about 5s", mq.stopping(queue, dict(entry, stopsWhenRemoved=5)))
            older = mq.stopping(queue, entry)
        self.assertIn("does not stop a gate for a removal: its gate runs on until its lanes end, at most 6 h a lane, "
                      "and holds the queue until then", older)
        with patch.object(mq.Queue, "working", return_value=False):
            self.assertIn("no worker runs, so no gate of it is left to stop", mq.stopping(queue, entry))


class UngatedAheadOfARound(Fixture):
    """An entry qk land --front --no-gate put first lands ahead of a round whose gate waits to start, which then gates
    again on top of it, and waits only for a gate that runs, which `qk queue status` says (vocaro/queuekeeper#26)."""
    WHY = "a docs fix every session needs now"
    LIMIT = 60  # seconds a test waits for what it watches for, far past what it takes

    def setUp(self):
        super().setUp()
        for name, value in (("apart", BOTH_HERE), ("BESIDE_POLL", 0.02), ("offerable", lambda config, lanes: None),
                            ("STACK_POLL", 0.1), ("REMOVAL_POLL", 0.1)):
            patcher = patch.object(mq, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        starting = patch.object(mq.Queue, "start")
        starting.start()
        self.addCleanup(starting.stop)
        # Only the gate lane runs, as the fixture's project has no preflight lane, so that the ungated landing runs no
        # lane and the gate's run is the one timed.

    def until(self, happened, what):
        ends = time.monotonic() + self.LIMIT
        while not happened():
            if time.monotonic() > ends: raise AssertionError(f"no {what} within {self.LIMIT}s")
            time.sleep(0.02)

    def arrive(self, branch):
        """Add branch as a session's qk land --front --no-gate does while the worker runs."""
        with patch.object(mq, "check"), patch("builtins.print"):
            return mq.add(self.repo, branch, front=True, no_gate=True, why=self.WHY)

    def waits_for_admission(self):
        """The gate lane's record as qk run writes it while the lane waits for admission (lane_wait.waiting)."""
        path = mq.lane_wait.path_of(mq.Queue(self.repo).checkout, "gate")
        now = time.time()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schemaVersion": mq.lane_wait.SCHEMA, "kind": mq.lane_wait.ADMISSION,
                                    "reason": "another project's whole-host gate holds this Mac",
                                    "mac": mq.lane_wait.HERE, "offer": None, "stranded": False, "pid": os.getpid(),
                                    "admitted": False, "since": now, "written": now}))

    def worked(self, action):
        """Run the worker while action runs on its own thread, as a session's commands do; what the worker said."""
        failed = []
        def act():
            try: action()
            except BaseException as error: failed.append(error)
        thread = threading.Thread(target=act)
        with contextlib.redirect_stdout(io.StringIO()) as said:
            thread.start()
            try: self.assertEqual(self.work(), 0)
            finally: thread.join(self.LIMIT)
        if failed: raise failed[0]
        return said.getvalue()

    def subjects(self):
        run(self.repo, "git", "fetch", "-q", "origin")
        return run(self.repo, "git", "log", "-3", "--format=%s", "origin/main").splitlines()

    def test_it_lands_ahead_of_a_round_waiting_for_admission(self):
        self.commit("hold", "a"); self.commit("fix", "fix")
        [a] = self.add("a")
        (self.base / "gates.release.2").write_text("")  # a's gate again, on top of the fix, runs through
        arrived = []
        def arrive():
            self.until(self.counter.exists, "gate of a")
            self.waits_for_admission()
            arrived.append(self.arrive("fix"))
            # The fix lands while a's first gate still holds; released then either way, so that a worker that waits
            # for it fails this test rather than hang it.
            try: self.until(lambda: self.state(arrived[0])["state"] == mq.LANDED, "landing of the fix")
            finally: (self.base / "gates.release.1").write_text("")
        log = self.worked(arrive)
        [fix] = arrived
        self.assertEqual((self.state(fix)["state"], self.state(a)["state"]), ("landed", "landed"), log)
        # The fix landed first, and a gated again on top of it.
        self.assertEqual(self.subjects()[:2], ["Add hold", "Add fix"], log)
        self.assertEqual(self.gates(), 2, log)
        self.assertIn(mq.UNGATED, run(self.repo, "git", "log", "-1", "--format=%B", "origin/main~1"))
        self.assertIn(f"gate: stopped before it started, as {fix} lands first without the gate, as qk land --front "
                      "--no-gate asked, while gate waited for admission on this Mac", log)
        self.assertIn("which stopped the gate before it started: the batch gates again on top of it", log)
        self.assertNotIn("no verdict", log)
        self.assertNotIn("unmeasured", log)
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_an_entry_of_the_round_given_both_again_leaves_it(self):
        """qk land --front --no-gate again for an entry whose round's gate waits for admission takes it out of that
        round, which gates again on top of it, as on 2026-11-15, when only `qk queue remove` did."""
        self.commit("hold", "a"); self.commit("fix", "fix")
        a, fix = self.add("a", "fix")
        (self.base / "gates.release.2").write_text("")  # a's gate again, on top of the fix, runs through
        said = []
        def again():
            self.until(self.counter.exists, "gate of a and the fix")
            self.waits_for_admission()
            # Its own lines, read from print, since the worker on the other thread writes to the same stdout.
            with patch("builtins.print", side_effect=lambda *words, **_: said.append(" ".join(map(str, words)))):
                mq.add(self.repo, "fix", front=True, no_gate=True, why=self.WHY)
            try: self.until(lambda: self.state(fix)["state"] == mq.LANDED, "landing of the fix")
            finally: (self.base / "gates.release.1").write_text("")
        log = self.worked(again)
        self.assertIn(f"queue: {fix} is testing: the worker takes it out of its round", "\n".join(said))
        self.assertNotIn("changes nothing now", "\n".join(said))
        self.assertEqual((self.state(fix)["state"], self.state(a)["state"]), ("landed", "landed"), log)
        self.assertEqual(self.subjects()[:2], ["Add hold", "Add fix"], log)
        self.assertEqual(self.gates(), 2, log)
        self.assertIn(mq.UNGATED, run(self.repo, "git", "log", "-1", "--format=%B", "origin/main~1"))
        self.assertIn(f"gate: stopped before it started, as {fix} lands first without the gate", log)

    def test_another_option_of_a_testing_entry_says_how_to_land_it_ungated(self):
        """--no-gate alone, given again to an entry in its round, changes nothing, and says what would."""
        self.commit("fix", "fix")
        [fix] = self.add("fix")
        queue = mq.Queue(self.repo)
        queue.mark([{"id": fix}], mq.TESTING)
        out = io.StringIO()
        with contextlib.redirect_stderr(out), contextlib.redirect_stdout(io.StringIO()):
            mq.promote(queue, {"id": fix}, {"noGate": True, "aheadWhy": self.WHY})
        self.assertIn(f"{fix} is testing, so --no-gate changes nothing now", out.getvalue())
        self.assertIn(f"give --front and --no-gate together, which take it out of a round whose gate waits to start, "
                      f"or run `qk queue remove {fix}` and land it again with --no-gate", out.getvalue())
        self.assertFalse(self.state(fix).get("noGate"))

    def test_it_waits_for_a_gate_that_runs_and_status_says_so(self):
        self.commit("hold", "a"); self.commit("fix", "fix")
        [a] = self.add("a")
        seen = []
        def arrive():
            self.until(self.counter.exists, "gate of a")
            fix = self.arrive("fix")
            time.sleep(1)  # ten looks for an entry ahead of the gate, which a running gate gives none
            out = io.StringIO()
            with contextlib.redirect_stdout(out): mq.status(self.repo)
            seen.append((fix, self.state(fix)["state"], out.getvalue()))
            (self.base / "gates.release.1").write_text("")
        log = self.worked(arrive)
        [(fix, state, status)] = seen
        self.assertEqual(state, "queued", log)
        self.assertRegex(status, f"{fix} .*\n(.*\n)*? +waits for the running gate of {a}, which has run \\d+s")
        self.assertEqual((self.state(fix)["state"], self.state(a)["state"]), ("landed", "landed"), log)
        self.assertEqual(self.subjects()[:2], ["Add fix", "Add hold"], log)
        self.assertEqual(self.gates(), 1, log)
        self.assertNotIn("stopped before it started", log)

    def test_what_status_says_it_waits_for(self):
        """Between rounds nothing; a gate that runs, but no stacked one, and its time; else the round it goes ahead
        of."""
        self.assertIsNone(mq.ahead_of_round({}))
        running = {"lane": "gate", "began": 1000, "entries": ["a"], "waiting": None}
        waiting = {**running, "waiting": "admission on this Mac: busy"}
        self.assertEqual(mq.ahead_of_round({"entries": ["a"], "gates": {"batch": running}}, at=1185),
                         "waits for the running gate of a, which has run 3m05s")
        self.assertEqual(mq.ahead_of_round({"entries": ["a"], "gates": {"batch": waiting, "stacked": running}},
                                           at=1185),
                         "lands ahead of the round of a, whose gate waits to start: the worker stops it within about "
                         "0.1s")
        self.assertEqual(mq.ahead_of_round({"entries": ["a"], "gates": {"older half": waiting,
                                                                         "newer half": running}}, at=1060),
                         "waits for the running gate of a, which has run 1m00s")


# What the module says before a test's patches: how the second gate of a pair is kept off the first gate's Mac, and
# which lanes may go to another Mac.
APART = mq.apart


OFFERABLE = mq.offerable


if __name__ == "__main__":
    unittest.main()

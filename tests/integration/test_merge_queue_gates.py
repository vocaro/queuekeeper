"""The merge queue against real Git repositories: gate commands, their refusals, the doctor, and lane placement and starting."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper import agent_results, cli, events, merge_queue as mq, offload_host
import host_isolation
from host_isolation import stretched

from test_support import farm as farm_fixture
from test_support.queue import FLAGGED, Fixture, local_toolkit, run
from test_support.queue_parts import BOTH_HERE, CHECK, installed_qk_refuses

shard_by = "class"


ISOLATED ="import unittest\nimport host_isolation\n\nclass T(unittest.TestCase):\n    def test_t(self): pass\n"


UNISOLATED = "import unittest\n\nclass T(unittest.TestCase):\n    def test_t(self): pass\n"


# What the gate of 2026-11-07 was refused with, in the checkout it ran in (historical issue 280, #290).
REFUSED_LINE = ("queuekeeper unittest: test_forgot.py must import host_isolation at its top level, as every test module beside "
                "/queue/checkout/tests/host_isolation.py does; nothing ran")


class UnittestGate(Fixture):
    """A project whose gate is qk unittest over tests/, which keeps its tests off the real hosts in host_isolation.py,
    as the toolkit's does. No test here runs a gate: qk land's checks and `qk queue doctor` read trees and logs."""
    def setUp(self):
        super().setUp()
        config = self.config()
        config["lanes"]["gate"] = {"command": ["python3", "scripts/qk", "unittest", "-s", "tests", "--split", "test",
                                               "-v"]}
        (self.repo / "tests").mkdir()
        (self.repo / "tests/host_isolation.py").write_text("")
        (self.repo / "tests/test_ok.py").write_text(ISOLATED)
        run(self.repo, "git", "add", "tests")
        self.publish(config, "Gate on qk unittest")

    def land(self, branch, **options):
        """(the new entry's ID or None, what qk land said, the error it refused with or None), no worker started."""
        said, error = io.StringIO(), None
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            try: mq.add(self.repo, branch, **options)
            except mq.Refused as refused: error = str(refused)
        identifier = next((e["id"] for e in reversed(mq.Queue(self.repo).all())
                           if e["branch"] == branch and e["state"] in mq.WAITING), None)
        return identifier, said.getvalue(), error


class CheckedBeforeRunning(UnittestGate):
    """qk land and `qk queue add` run qk unittest's checks before a run on the entry's tree, and refuse an entry
    that a gate would refuse in seconds having run nothing."""
    def test_a_module_without_host_isolation_is_refused_with_the_refusal_line_and_nothing_is_queued(self):
        self.commit("tests/test_forgot.py", "forgot", UNISOLATED)
        identifier, _, error = self.land("forgot")
        self.assertIsNone(identifier)
        self.assertEqual(mq.Queue(self.repo).all(), [])
        self.assertEqual(run(self.repo, "git", "for-each-ref", "refs/queuekeeper/queue"), "")
        self.assertIn("is not queued: qk unittest would refuse every gate holding it before running anything", error)
        self.assertIn(f"queuekeeper unittest: test_forgot.py must import host_isolation at its top level, as every test module "
                      f"beside {self.repo}/tests/host_isolation.py does; nothing ran", error)

    def test_eng_land_says_the_refusal_and_exits_1(self):
        import argparse
        parser = argparse.ArgumentParser()
        mq.land_arguments(parser)
        self.commit("tests/test_forgot.py", "forgot", UNISOLATED)
        said = io.StringIO()
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            self.assertEqual(mq.land(self.repo, parser.parse_args(["forgot"]), self.repo), 1)
        self.assertIn("queuekeeper: ", said.getvalue())
        self.assertIn("test_forgot.py must import host_isolation", said.getvalue())
        self.assertEqual(mq.Queue(self.repo).all(), [])

    def test_a_module_that_does_not_parse_is_refused(self):
        self.commit("tests/test_broken.py", "broken", "import host_isolation\ndef (:\n")
        identifier, _, error = self.land("broken")
        self.assertIsNone(identifier)
        self.assertIn("queuekeeper unittest: test_broken.py does not parse (invalid syntax, line 2); nothing ran", error)

    def test_nested_modules_are_refused_in_the_submitted_tree(self):
        self.commit("tests/apple/test_forgot.py", "nested", UNISOLATED)
        identifier, _, error = self.land("nested")
        self.assertIsNone(identifier)
        self.assertIn("apple/test_forgot.py must import host_isolation", error)
        self.assertEqual(mq.Queue(self.repo).all(), [])

    def test_an_isolated_module_is_queued(self):
        # The positive control.
        self.commit("tests/test_new.py", "new", ISOLATED)
        identifier, _, error = self.land("new")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")

    def test_a_refusal_main_already_has_is_not_the_entrys(self):
        # main took a module without the import past the queue: an entry that adds nothing of the kind is queued.
        run(self.repo, "git", "checkout", "-q", "main")
        (self.repo / "tests/test_old.py").write_text(UNISOLATED)
        run(self.repo, "git", "add", "tests/test_old.py")
        run(self.repo, "git", "commit", "-qm", "Past the queue")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("other", "other")
        identifier, _, error = self.land("other")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")
        # An entry that adds a second such module is still refused, naming its own.
        self.commit("tests/test_forgot.py", "forgot", UNISOLATED)
        identifier, _, error = self.land("forgot")
        self.assertIsNone(identifier)
        self.assertIn("test_forgot.py, test_old.py must import host_isolation", error)

    def test_a_gate_that_is_not_eng_unittest_is_not_checked(self):
        config = self.config()
        config["lanes"]["gate"] = {"command": ["python3", "lane.py", str(self.counter), str(self.status)]}
        self.publish(config)
        self.commit("tests/test_forgot.py", "forgot", UNISOLATED)
        identifier, _, error = self.land("forgot")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")

    def test_a_suite_without_host_isolation_or_a_module_its_pattern_skips_is_not_refused(self):
        config = self.config()
        config["lanes"]["gate"]["command"] += ["-p", "test_ok.py"]
        self.publish(config)
        self.commit("tests/test_forgot.py", "forgot", UNISOLATED)
        self.assertIsNone(self.land("forgot")[2])
        # Every module, in a suite without host_isolation.py.
        run(self.repo, "git", "checkout", "-q", "main")
        run(self.repo, "git", "rm", "-q", "tests/host_isolation.py")
        config["lanes"]["gate"]["command"] = config["lanes"]["gate"]["command"][:-2]
        self.publish(config, "No isolation")
        self.commit("tests/test_bare.py", "bare", UNISOLATED)
        self.assertIsNone(self.land("bare")[2])

    def test_the_suites_of_a_lanes_command(self):
        self.assertEqual(mq.suite_of(["python3", "scripts/qk", "unittest", "-s", "tests", "--split", "test", "-v"]),
                         ("tests", None))
        self.assertEqual(mq.suite_of(["python3", "scripts/qk", "unittest", "--start-directory=t", "-p", "a*.py",
                                      "--pattern=b*.py", "-j", "4"]), ("t", ["a*.py", "b*.py"]))
        self.assertEqual(mq.suite_of(["python3", "scripts/qk", "unittest"]), (".", None))
        self.assertIsNone(mq.suite_of(["python3", "lane.py"]))


class Placement(Fixture):
    def test_the_cli_checks_the_configured_gate_on_every_mac_without_starting_work(self):
        config = self.config()
        config["lanes"]["gate"].update(resource="heavy", wholeHost=True)
        self.publish(config)
        free = {"slots": 3, "slotsMax": 7, "busy": [], "busyLimit": 90}
        blocker = {"state": "queued", "kind": "exclusive", "pid": 12, "identity": "admission-12", "processStart": "start"}
        queued = {**free, "busy": [1], "queuedExclusive": "PID 12", "blockers": [blocker]}
        busy = {**free, "busy": [1]}
        with farm_fixture.only("worker", "gate-03", "gate-04"), \
                patch.object(mq.remote, "capacity_there", side_effect=[
                    queued, busy, mq.remote.Unreachable("gate-04 is offline", "wake it")
                ]) as probe, patch.object(offload_host, "capacity", return_value=free) as here, \
                patch.object(mq.Queue, "__init__", side_effect=AssertionError("placement touched the queue")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["--project", str(self.repo), "queue", "placement", "--json"]), 0)
        report = json.loads(output.getvalue())
        self.assertTrue(report["wholeHost"])
        self.assertEqual(report["remoteHosts"], ["worker", "gate-03", "gate-04"])
        self.assertEqual([row["status"] for row in report["hosts"]], ["waiting", "waiting", "unavailable", "eligible"])
        self.assertEqual(report["hosts"][0]["blockers"], [blocker])
        self.assertIn("exclusive work is queued ahead", report["hosts"][0]["reason"])
        self.assertIn("needs every guaranteed slot", report["hosts"][1]["reason"])
        self.assertEqual([call.args[0] for call in probe.call_args_list], report["remoteHosts"])
        self.assertTrue(all(call.kwargs == {"diagnostic": True} for call in probe.call_args_list))
        here.assert_called_once_with(diagnostic=True)

    def test_a_paused_mac_is_named_with_who_paused_it_and_why(self):
        config = self.config()
        config["lanes"]["local"] = {"command": ["true"], "here": "it reads this Mac's keychain"}
        self.publish(config)
        kept = farm_fixture.mac("gate-03", state="paused")
        kept.update(pausedBecause="gate pass",
                    pause={"reason": "gate pass", "owner": "flexolio", "at": "2026-11-30T13:39:00Z"})

        def said(*words):
            with farm_fixture.only(kept, farm_fixture.mac("old", state="paused")), \
                    patch.object(offload_host, "capacity", return_value={"slots": 3, "slotsMax": 7, "busy": [], "busyLimit": 90}), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["--project", str(self.repo), "queue", "placement", *words]), 0)
            return output.getvalue()
        text = said("gate")
        self.assertIn("the farm's Macs: none\npaused: gate-03 (gate pass; by flexolio, 2026-11-30T13:39:00Z)\n"
                      "paused: old (who paused it, why and when were not recorded)\n", text)
        self.assertEqual(json.loads(said("gate", "--json"))["paused"], [
            {"host": "gate-03", "ssh": "gate-03", "recorded": True, "reason": "gate pass", "owner": "flexolio",
             "at": "2026-11-30T13:39:00Z"},
            {"host": "old", "ssh": "old", "recorded": False, "reason": None, "owner": None, "at": None}])
        self.assertNotIn("paused:", said("local"))
        self.assertEqual(json.loads(said("local", "--json"))["paused"], [])

    def probe(self, *words):
        """(exit status, output) of `qk queue placement` with words, on a farm of one other Mac, studio, which has the label
        apple-m5-max, and this Mac, which has none."""
        free = {"slots": 3, "slotsMax": 7, "busy": [], "busyLimit": 90}
        with farm_fixture.only("studio"), \
                patch.object(mq.remote, "capacity_there", return_value={**free, "labels": ["apple-m5-max"]}), \
                patch.object(offload_host, "capacity", return_value={**free, "labels": []}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            status_ = cli.main(["--project", str(self.repo), "queue", "placement", *words])
        return status_, output.getvalue()

    def test_a_working_trees_label_change_is_checked_before_it_lands(self):
        # vocaro/queuekeeper#278: origin/main's gate needs no label; the working tree's, not yet committed, needs one.
        self.publish(self.config())
        main = mq.main_commit(self.repo)
        config = self.config()
        config["lanes"]["gate"]["labels"] = ["apple-m5-max"]
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        status_, said = self.probe("gate", "--json")
        self.assertEqual(status_, 0)
        report = json.loads(said)
        self.assertEqual((report["source"], report["commit"], report["labels"]), ("main", main, []))
        self.assertEqual(report["config"], f"origin/main ({main[:12]})")
        self.assertIn("working tree changes gate's labels", report["workingTreeDiffers"])
        self.assertIn("--worktree", report["workingTreeDiffers"])
        self.assertEqual([row["status"] for row in report["hosts"]], ["eligible", "eligible"])
        # Read from the working tree, the new label is the lane's, and this Mac, which lacks it, declines.
        status_, said = self.probe("gate", "--worktree", "--json")
        self.assertEqual(status_, 0)
        report = json.loads(said)
        self.assertEqual((report["source"], report["commit"], report["labels"]), ("worktree", None, ["apple-m5-max"]))
        self.assertIn(str(self.repo / "queuekeeper.json"), report["config"])
        self.assertNotIn("workingTreeDiffers", report)
        self.assertEqual([row["status"] for row in report["hosts"]], ["eligible", "waiting"])
        self.assertIn("lacks the label apple-m5-max that the work needs", report["hosts"][1]["reason"])
        # The text names the file it read and the lane's labels.
        status_, said = self.probe("gate", "--worktree")
        self.assertEqual(status_, 0)
        self.assertIn("gate from this checkout's working tree (", said)
        self.assertIn("labels: apple-m5-max)", said)
        status_, said = self.probe("gate")
        self.assertIn(f"gate from origin/main ({main[:12]})", said)
        self.assertIn("labels: none)", said)
        self.assertIn("note: this checkout's working tree changes gate's labels", said)

    def test_a_ref_is_read_as_committed(self):
        self.publish(self.config())
        config = self.config()
        config["lanes"]["gate"]["labels"] = ["apple-m5-max"]
        self.commit("queuekeeper.json", "labelled", json.dumps(config))
        tip = run(self.repo, "git", "rev-parse", "HEAD")
        # The working tree is put back to origin/main's, so that only the ref holds the label.
        run(self.repo, "git", "checkout", "-q", "--detach", "origin/main")
        status_, said = self.probe("gate", "--ref", "labelled", "--json")
        self.assertEqual(status_, 0)
        report = json.loads(said)
        self.assertEqual((report["source"], report["commit"], report["labels"]), ("ref", tip, ["apple-m5-max"]))
        self.assertEqual(report["config"], f"labelled ({tip[:12]})")
        self.assertEqual([row["status"] for row in report["hosts"]], ["eligible", "waiting"])
        # A working tree that agrees with origin/main is not noted.
        status_, said = self.probe("gate", "--json")
        self.assertNotIn("workingTreeDiffers", json.loads(said))
        # A ref that names nothing is refused, and --ref and --worktree are not both taken.
        with contextlib.redirect_stderr(io.StringIO()) as error:
            status_, said = self.probe("gate", "--ref", "no-such-branch")
        self.assertNotEqual(status_, 0)
        self.assertIn("no-such-branch names no commit", error.getvalue() + said)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.probe("gate", "--ref", "labelled", "--worktree")


class Doctor(UnittestGate):
    """`qk queue doctor` reads the queue for the signs that it is stuck rather than testing, says what each means and
    what heals it, and changes nothing."""
    def doctor(self, working=True):
        said = io.StringIO()
        with patch.object(mq.Queue, "working", return_value=working), contextlib.redirect_stdout(said):
            status_ = mq.doctor(self.repo)
        with patch.object(mq.Queue, "working", return_value=working), contextlib.redirect_stdout(io.StringIO()) as js:
            self.assertEqual(mq.doctor(self.repo, as_json=True), status_)
        return status_, said.getvalue(), json.loads(js.getvalue())

    def gate_log(self, name, text, at):
        path = mq.Queue(self.repo).logs / f"{name}-gate.log"
        path.write_text(text)
        os.utime(path, (at, at))
        return path

    def snapshot(self):
        queue = mq.Queue(self.repo)
        return [(e["id"], e["state"]) for e in queue.all()], queue.held()

    def test_a_healthy_queue_is_healthy(self):
        # The negative control: an entry waiting with a worker, and the newest gate gave a verdict, even though an
        # older one was refused.
        self.commit("tests/test_new.py", "new", ISOLATED)
        self.add("new")
        self.gate_log("20261107-150000-aaaaaaaa", REFUSED_LINE + "\n", 1000)
        self.gate_log("20261107-160000-bbbbbbbb", "queuekeeper unittest: 9 tests (0 skipped) in 9 processes, 4 at a time, "
                      "1.0s: FAILED: test_x.T.test_t (FAILED (failures=1), status 1)\n", 2000)
        status_, said, found = self.doctor()
        self.assertEqual(status_, 0, said)
        self.assertIn("qk queue doctor: healthy: 1 entry waiting, worker running", said)
        self.assertEqual(found["findings"], [])
        self.assertTrue(found["healthy"])

    def test_a_gate_waiting_for_admission_points_to_eng_admissions_now_without_a_finding(self):
        # historical issue 342: a brief wait gets a pointer and does not make a finding.
        self.commit("tests/test_new.py", "new", ISOLATED)
        self.add("new")
        queue = mq.Queue(self.repo)
        queue.note(lambda state: state.setdefault("gates", {}).__setitem__("main", {
            "lane": "gate", "waiting": "admission on this Mac: all 3 guaranteed slots are busy",
            "waitingKind": "admission", "waitingSince": time.time() - 120}))
        from queuekeeper import offload_host, remote
        with patch.object(offload_host, "admissions_now", return_value=self.reading()), \
                patch.object(remote, "admissions_there", return_value=self.reading()):
            status_, said, found = self.doctor()
        self.assertEqual((status_, found["healthy"], found["findings"]), (0, True, []))
        self.assertIn("qk queue doctor: healthy", said)
        self.assertIn("note: the main gate's gate has waited 2m", said)
        self.assertIn("`python3 scripts/qk admissions now`", found["hints"][0])
        # The negative control: a gate waiting for something else, or with no worker, has no pointer.
        queue.note(lambda state: state["gates"]["main"].update(waitingKind="screen"))
        self.assertFalse(any("admissions now" in hint for hint in self.doctor()[2]["hints"]))
        queue.note(lambda state: state["gates"]["main"].update(waitingKind="admission"))
        self.assertFalse(any("admissions now" in hint for hint in self.doctor(working=False)[2]["hints"]))

    # vocaro/queuekeeper#89: on 2026-11-11 ExampleApp's gate waited 45 minutes on this Mac, 83% idle, behind one slot
    # held by another session's iPad Quick Look run at about 3% CPU, while doctor said healthy.
    REFUSAL = "all 3 guaranteed slots are busy"
    QUICK_LOOK = {"identity": "q", "label": "python3 scripts/qk run quicklook-ipad", "pid": 4242, "start": "x",
                  "heldSeconds": 5 * 3600, "process": "running", "cpuPercent": 3.0, "exclusive": False,
                  "wholeHost": False, "model": False, "guaranteed": [0], "extra": [], "slots": [0], "stranded": False,
                  "origin": {"repository": "ExampleApp", "branch": "quicklook",
                             "worktree": "/Users/x/.claude/worktrees/quicklook-ipad", "session": "local_1"}}

    def waiting_gate(self, minutes, mac="this Mac"):
        """A worker's account of a gate waiting minutes for admission on mac, as GateWatch records it."""
        self.commit("tests/test_new.py", "new", ISOLATED)
        self.add("new")
        queue = mq.Queue(self.repo)
        queue.note(lambda state: state.setdefault("gates", {}).__setitem__("main", {
            "lane": "gate", "waiting": f"admission on {mac}: {self.REFUSAL}", "waitingKind": "admission",
            "waitingOn": mac, "waitingSince": time.time() - minutes * 60}))
        return queue

    def reading(self, *holders):
        """offload_host.admissions_now's reading of a Mac with holders, as `qk admissions now` takes it."""
        return {"schemaVersion": 1, "mac": "m", "observedAt": time.time(), "state": "observed", "reasons": [],
                "namespace": {"shared": True}, "limits": {"slots": 3, "slotsMax": 4}, "slots": [], "model": {"holder": None},
                "holders": list(holders), "unattributed": [], "waiters": []}

    def test_a_gate_held_back_long_by_a_light_holder_on_an_idle_mac_names_the_holder_and_changes_nothing(self):
        queue = self.waiting_gate(45)
        unsure = {**self.QUICK_LOOK, "identity": "u", "label": "python3 scripts/qk admit -- xcodebuild test", "pid": 77,
                  "heldSeconds": 600, "process": "unknown", "cpuPercent": None, "origin": None}
        before, account = self.snapshot(), queue.round_state()["gates"]
        from queuekeeper import remote
        # A holder admission reclaimed lately holds nothing, and is named apart from the holders (vocaro/queuekeeper#23).
        reclaimed = {"identity": "g", "label": "ExampleLibrary swift-tests", "pid": 14501, "kind": "heavy", "slots": [2],
                     "process": "ended", "why": "its PID 14501 is gone", "reclaimedSeconds": 65.0}
        reading = {**self.reading(self.QUICK_LOOK, unsure), "reclaimed": [reclaimed]}
        with patch.object(offload_host, "admissions_now", return_value=reading), \
                patch.object(remote, "admissions_there", side_effect=AssertionError("asked another Mac")):
            status_, said, found = self.doctor()
        self.assertEqual((status_, found["healthy"]), (1, False), said)
        (finding,) = found["findings"]
        self.assertEqual(finding["signal"], "held back on a Mac with spare CPU")
        diagnosis = finding["diagnosis"]
        # What it waits behind, in the waiter's own words, and how idle the Mac is. The wait is read against the clock
        # at the doctor's look, so its seconds are whatever the run took to get there: only its minutes are fixed
        # (vocaro/queuekeeper#124).
        self.assertIn("the main gate's gate has waited 45m", diagnosis)
        self.assertIn(f"s for admission on this Mac: {self.REFUSAL}, while this Mac is 25% busy, under its 75% limit",
                      diagnosis)
        # Each holder: command, PID, hold time, CPU use and where its work comes from.
        self.assertIn("python3 scripts/qk run quicklook-ipad (PID 4242, held 5h00m, CPU 3% of one core, with what it "
                      "started, from repository ExampleApp, branch quicklook, worktree "
                      "/Users/x/.claude/worktrees/quicklook-ipad, session local_1", diagnosis)
        # A holder whose process could not be checked (vocaro/queuekeeper#23) is said so, never guessed light, and
        # that admission frees it at its next attempt.
        self.assertIn("python3 scripts/qk admit -- xcodebuild test (PID 77, held 10m00s, its process could not be "
                      "checked, so its CPU use is unknown, and admission frees its slots at its next attempt, where its "
                      "work comes from was not recorded)", diagnosis)
        self.assertIn(". Reclaimed lately, holding nothing now: ExampleLibrary swift-tests (PID 14501, slot 2, reclaimed 1m05s "
                      "ago: its process had ended, its PID 14501 is gone) (vocaro/queuekeeper#89)", diagnosis)
        self.assertEqual(finding["reclaimed"], [reclaimed])
        self.assertIn("qk admissions now", finding["remedy"])
        self.assertEqual([holder["pid"] for holder in finding["holders"]], [4242, 77])
        self.assertIn("held back on a Mac with spare CPU: the main gate's gate has waited", said)
        self.assertEqual((self.snapshot(), queue.round_state()["gates"]), (before, account))
        self.busy_of.assert_called_with(None)

    def test_doctor_names_only_current_quiet_lanes_of_a_verified_holder(self):
        queue = self.waiting_gate(45)
        before, account = self.snapshot(), queue.round_state()["gates"]
        quiet = {"lane": "quicklook-ipad", "state": "quiet", "quietSeconds": 620.0, "thresholdSeconds": 600}
        holder = {**self.QUICK_LOOK, "progress": [
            quiet,
            {**quiet, "lane": "working", "state": "observing", "quietSeconds": 5.0, "maximumQuietSeconds": 620.0},
            {**quiet, "lane": "unobservable", "state": "unobservable", "quietSeconds": None},
            {**quiet, "lane": "below-bound", "quietSeconds": 90.0},
            {**quiet, "lane": "invalid", "quietSeconds": "620"},
        ]}
        unknown = {**holder, "identity": "u", "process": "unknown", "progress": [{**quiet, "lane": "dead-reporter"}]}
        stranded = {**holder, "identity": "s", "stranded": True, "progress": [{**quiet, "lane": "stranded-run"}]}
        with patch.object(offload_host, "admissions_now", return_value=self.reading(holder, unknown, stranded)) as here:
            status_, said, report = self.doctor()
        self.assertEqual(here.call_count, 2, "one admission read each for text and JSON")
        self.assertEqual(status_, 1)
        expected = "quicklook-ipad observed quiet for 620s (stall bound 600s)"
        finding, = report["findings"]
        self.assertEqual(finding["signal"], "held back on a Mac with spare CPU")
        self.assertIn(expected, said)
        self.assertIn(expected, finding["diagnosis"])
        for lane in ("working", "unobservable", "below-bound", "invalid", "dead-reporter", "stranded-run"):
            self.assertNotIn(f"{lane} observed quiet", said)
        self.assertEqual((self.snapshot(), queue.round_state()["gates"]), (before, account))

    def test_doctor_reports_a_verified_quiet_holder_on_an_idle_queue(self):
        quiet = {"lane": "quicklook-ipad", "state": "quiet", "quietSeconds": 620.0, "thresholdSeconds": 600}
        holder = {**self.QUICK_LOOK, "progress": [quiet]}
        working = {**holder, "progress": [{**quiet, "state": "observing", "quietSeconds": 20.0}]}
        unknown = {**holder, "process": "unknown"}
        stranded = {**holder, "stranded": True}
        before = self.snapshot()
        with patch.object(mq.farm, "destinations", return_value=("studio",)), \
                patch.object(mq.lane_wait, "farm_mac", return_value="Studio"), \
                patch.object(offload_host, "admissions_now", return_value=self.reading(working, unknown, stranded)), \
                patch.object(mq.remote, "admissions_there", return_value=self.reading(holder)):
            status_, said, report = self.doctor(working=False)
        self.assertEqual((status_, report["healthy"], report["waiting"], report["worker"]), (1, False, 0, False), said)
        finding, = report["findings"]
        self.assertEqual((finding["signal"], finding["mac"], finding["holder"]),
                         ("quiet admission holder", "Studio", holder))
        self.assertIn("Studio:", finding["diagnosis"])
        self.assertIn("quicklook-ipad observed quiet for 620s (stall bound 600s)", said)
        self.assertEqual(self.snapshot(), before)

    def test_doctor_notes_a_holder_whose_files_have_not_moved_and_finds_nothing(self):
        """vocaro/queuekeeper#70: a holder that declares no `stall` is judged by no measured bound, so its files'
        silence past a running gate's is a note that changes nothing, never a finding."""
        unmoved = {**self.QUICK_LOOK, "progress": [], "activity": {"quietSeconds": 1500.0, "source": "a lane's log"}}
        moving = {**unmoved, "identity": "m", "pid": 4243, "activity": {"quietSeconds": 30.0, "source": "a lane's log"}}
        never = {**unmoved, "identity": "n", "pid": 4244, "activity": {"quietSeconds": 2400.0, "source": None}}
        # Negative controls: one its own stall observation covers, one that does not run, a stranded one, and one whose
        # entry named no directory.
        observed = {**unmoved, "identity": "o", "pid": 4245, "progress": [{"lane": "x", "state": "observing"}]}
        ended = {**unmoved, "identity": "e", "pid": 4246, "process": "ended"}
        stranded = {**unmoved, "identity": "s", "pid": 4247, "stranded": True}
        unnamed = {**unmoved, "identity": "u", "pid": 4248, "activity": None}
        before = self.snapshot()
        with patch.object(mq.farm, "destinations", return_value=()), \
                patch.object(offload_host, "admissions_now",
                             return_value=self.reading(unmoved, moving, never, observed, ended, stranded, unnamed)):
            status_, said, report = self.doctor(working=False)
        self.assertEqual((status_, report["healthy"], report["findings"]), (0, True, []), said)
        notes = [hint for hint in report["hints"] if hint.startswith("unmoved admission holder")]
        self.assertEqual(len(notes), 2, notes)
        self.assertIn("unmoved admission holder on this Mac: python3 scripts/qk run quicklook-ipad (PID 4242, held "
                      "5h00m, CPU 3% of one core, with what it started, from repository ExampleApp, branch quicklook, "
                      "worktree /Users/x/.claude/worktrees/quicklook-ipad, session local_1; a lane's log last changed "
                      "25m00s ago): longer than the 15m00s a running gate may go unmoved, the default bound, as no "
                      "past holds of it were read on this Mac; report only", notes[0])
        self.assertIn("(PID 4244,", notes[1])
        self.assertIn("nothing its work writes has changed in the 40m00s since it was admitted", notes[1])
        self.assertIn("note: unmoved admission holder on this Mac", said)
        self.assertEqual(self.snapshot(), before)
        # The time a holder's files last moved is named wherever doctor names the holder.
        self.assertIn("; a lane's log last changed 30s ago)", mq.holder_words(moving))

    def test_an_unmoved_holder_is_judged_by_its_lanes_own_past_holds_and_the_note_says_which_bound(self):
        """vocaro/queuekeeper#70: a long, quiet lane, such as a UI-test lane that writes little until a test bundle
        ends, is judged by what its own past holds measure, not the general default, and the note names the bound
        that applied and where it came from."""
        def holder(identity, quiet, bound):
            return {**self.QUICK_LOOK, "identity": identity, "pid": 4200 + len(identity), "progress": [],
                    "label": f"ExampleApp {identity}", "activity": {"quietSeconds": quiet, "source": "a lane's log"},
                    "quietBound": bound}
        measured = {"holds": 5, "longestSeconds": 3247.0, "needed": 5, "seconds": 4870.5}
        few = {"holds": 3, "longestSeconds": 3247.0, "needed": 5, "seconds": None}
        short = {"holds": 6, "longestSeconds": 120.0, "needed": 5, "seconds": 180.0}
        holders = [
            holder("ordinary", 2100.0, measured),  # 35 minutes quiet, as such a lane is on every run: no note
            holder("beyond", 5000.0, measured),  # quieter than any of its holds took, with the margin
            holder("few", 1500.0, few),  # too few readings: the default, which says so
            holder("none", 1500.0, {**few, "holds": 0, "longestSeconds": None}),
            holder("brief", 600.0, short),  # a short lane's measure never shortens the default
            holder("briefer", 1000.0, short)]
        with patch.object(mq.farm, "destinations", return_value=()), \
                patch.object(offload_host, "admissions_now", return_value=self.reading(*holders)):
            status_, said, report = self.doctor(working=False)
        self.assertEqual((status_, report["findings"]), (0, []), said)
        notes = {hint.split("ExampleApp ", 1)[1].split(" ", 1)[0]: hint.split(" ago): ", 1)[1]
                 for hint in report["hints"] if hint.startswith("unmoved admission holder")}
        self.assertEqual(set(notes), {"beyond", "few", "none", "briefer"}, report["hints"])
        self.assertTrue(notes["beyond"].startswith(
            "longer than the 1h21m bound measured from its 5 past holds on this Mac (1.5 times the longest of them, "
            "54m07s); report only (vocaro/queuekeeper#70)"), notes["beyond"])
        self.assertTrue(notes["few"].startswith(
            "longer than the 15m00s a running gate may go unmoved, the default bound, as only 3 past holds of it are "
            "logged on this Mac, of the 5 a measured bound needs (the longest 54m07s); report only"), notes["few"])
        self.assertIn("the default bound, as no past holds of it are logged on this Mac, of the 5 a measured bound "
                      "needs; report only", notes["none"])
        self.assertIn("the default bound, which is longer than the 3m00s measured from its 6 past holds on this Mac "
                      "(1.5 times the longest of them, 2m00s); report only", notes["briefer"])

    def test_an_unmoved_holder_is_judged_by_the_bound_its_lane_declares_ahead_of_its_past_holds(self):
        """vocaro/queuekeeper#70: a lane's unmovedMinutes, which admission records as unmovedSeconds, judges its
        holder ahead of what its past holds measure or the default, longer or shorter, and the note says so."""
        def holder(identity, quiet, declared):
            return {**self.QUICK_LOOK, "identity": identity, "pid": 4300 + len(identity), "progress": [],
                    "label": f"ExampleApp {identity}", "activity": {"quietSeconds": quiet, "source": "a lane's log"},
                    "quietBound": {"holds": 5, "longestSeconds": 600.0, "needed": 5, "seconds": 900.0},
                    "unmovedSeconds": declared}
        holders = [holder("slow", 3000.0, 5400),  # 50 minutes quiet, under the 1h30m it declares: no note
                   holder("stuck", 6000.0, 5400),
                   holder("strict", 400.0, 300),  # a project may declare less than the default
                   holder("measured", 1000.0, None)]  # one that declares none keeps the measured bound
        with patch.object(mq.farm, "destinations", return_value=()), \
                patch.object(offload_host, "admissions_now", return_value=self.reading(*holders)):
            status_, said, report = self.doctor(working=False)
        self.assertEqual((status_, report["findings"]), (0, []), said)
        notes = {hint.split("ExampleApp ", 1)[1].split(" ", 1)[0]: hint.split(" ago): ", 1)[1]
                 for hint in report["hints"] if hint.startswith("unmoved admission holder")}
        self.assertEqual(set(notes), {"stuck", "strict", "measured"}, report["hints"])
        self.assertTrue(notes["stuck"].startswith(
            "longer than the 1h30m bound its lane declares (unmovedMinutes); report only (vocaro/queuekeeper#70)"),
            notes["stuck"])
        self.assertTrue(notes["strict"].startswith("longer than the 5m00s bound its lane declares"), notes["strict"])
        self.assertTrue(notes["measured"].startswith("longer than the 15m00s bound measured from its 5 past holds"),
                        notes["measured"])

    def test_a_gate_waiting_long_on_a_busy_mac_or_briefly_on_an_idle_one_is_no_finding(self):
        # A wait on a busy Mac is no finding. The separate progress read shows no quiet holders.
        self.waiting_gate(45)
        from queuekeeper import remote
        empty = (patch.object(offload_host, "admissions_now", return_value=self.reading()),
                 patch.object(remote, "admissions_there", return_value=self.reading()))
        self.busy_of.return_value = (90.0, 75.0, "this Mac")
        with empty[0], empty[1]: status_, said, found = self.doctor()
        self.assertEqual((status_, found["findings"]), (0, []), said)
        self.assertIn("note: the main gate's gate has waited 45m", said)
        # A busy share that cannot be read is unknown, never idle: a note, no finding.
        self.busy_of.return_value = None
        with empty[0], empty[1]: status_, said, found = self.doctor()
        self.assertEqual((status_, found["findings"]), (0, []), said)
        self.assertIn("whether this Mac has spare CPU is unknown, as its busy share could not be read", said)
        # Under the bound, an idle Mac's wait is read no further.
        self.busy_of.return_value = (25.0, 75.0, "this Mac")
        mq.Queue(self.repo).note(lambda state: state["gates"]["main"].update(
            waitingSince=time.time() - mq.IDLE_WAIT_SECONDS + 60))
        with empty[0], empty[1]: self.assertEqual(self.doctor()[2]["findings"], [])

    def test_a_gate_waiting_for_the_farm_mac_reads_its_holders_there_or_says_unknown(self):
        self.waiting_gate(30, mac="worker")
        from queuekeeper import remote
        self.busy_of.return_value = (10.0, 75.0, "worker")
        with patch.object(offload_host, "admissions_now", side_effect=AssertionError("read this Mac")), \
                patch.object(remote, "admissions_there", return_value=self.reading(self.QUICK_LOOK)) as there:
            found = self.doctor()[2]
        self.busy_of.assert_called_with("worker")
        self.assertEqual(there.call_args.args[0], "worker")
        self.assertIn("while worker is 10% busy", found["findings"][0]["diagnosis"])
        self.assertIn("PID 4242, held 5h00m, CPU 3% of one core", found["findings"][0]["diagnosis"])
        with patch.object(remote, "admissions_there", side_effect=remote.Unreachable("worker did not answer in 10s", "wake it")):
            found = self.doctor()[2]
        self.assertIn("Holders: unknown: worker did not answer in 10s", found["findings"][0]["diagnosis"])
        self.assertIsNone(found["findings"][0]["holders"])

    def test_gates_refused_before_running_name_the_entry_that_brings_the_refusal_and_change_nothing(self):
        self.commit("tests/test_new.py", "new", ISOLATED)
        self.commit("tests/test_forgot.py", "forgot", UNISOLATED)
        self.commit("c", "c")
        # Queued as before qk land checked: by an older toolkit, or as the entry of 2026-11-07 was.
        with patch.object(mq, "checked_before_running"): ids = self.add("new", "forgot", "c")
        self.gate_log("20261107-165720-19efdd1d", REFUSED_LINE + "\n", 1000)
        self.gate_log("20261107-165854-a956c211", "heavy: slot 1\n" + REFUSED_LINE + "\n", 2000)
        before = self.snapshot()
        status_, said, found = self.doctor()
        self.assertEqual(status_, 1, said)
        signals = {finding["signal"]: finding for finding in found["findings"]}
        self.assertEqual(set(signals), {"refused gates", "refused before running"}, said)
        refused = signals["refused gates"]
        self.assertIn("2 gates since the last verdict ran nothing", refused["diagnosis"])
        self.assertIn(REFUSED_LINE, refused["diagnosis"])
        self.assertIn("20261107-165854-a956c211-gate.log, 20261107-165720-19efdd1d-gate.log", refused["diagnosis"])
        self.assertIn(f"{ids[1]} brings it", refused["remedy"])
        self.assertIn(f"`qk queue remove {ids[1]}`", refused["remedy"])
        self.assertNotIn(ids[0], said)
        self.assertNotIn(ids[2], said)
        self.assertIn(f"qk unittest refuses {ids[1]}'s tree before running anything", said)
        self.assertIn("and it changed nothing", said)
        self.assertEqual(self.snapshot(), before)

    def test_a_refusal_no_waiting_entry_brings_is_not_blamed_on_one(self):
        self.commit("c", "c")
        self.add("c")
        self.gate_log("20261107-165720-19efdd1d", REFUSED_LINE + "\n", 1000)
        status_, said, found = self.doctor()
        self.assertEqual(status_, 1, said)
        self.assertEqual([f["signal"] for f in found["findings"]], ["refused gates"])
        self.assertIn("1 gate since the last verdict ran nothing", said)
        self.assertIn("no waiting entry's tree alone is refused so", said)

    def test_gates_in_a_row_with_no_verdict_are_a_finding_and_one_is_not(self):
        self.gate_log("20261107-100000-aaaaaaaa", "queuekeeper: lane gate reached its limit\n", 1000)
        status_, said, _ = self.doctor()
        self.assertEqual(status_, 0, said)
        self.gate_log("20261107-110000-bbbbbbbb", "queuekeeper unittest: 9 tests (0 skipped) in 9 processes, 4 at a time, "
                      "1.0s: UNMEASURED: test_x (timed out after 1800s)\n", 2000)
        status_, said, found = self.doctor()
        self.assertEqual(status_, 1, said)
        self.assertEqual([f["signal"] for f in found["findings"]], ["no verdict"])
        self.assertIn("2 gates since the last verdict gave none", said)

    def test_stacked_admission_declines_neither_count_nor_hide_main_gate_no_verdicts(self):
        for number in range(mq.DOCTOR_LOGS + 1):
            self.gate_log(f"stack-{number}", f"nothing ran\n{mq.STACK_ADMISSION_DECLINED}\n", 1000 + number)
        status_, said, _ = self.doctor()
        self.assertEqual(status_, 0, said)
        # Real no-verdict runs still count, even with more than the log limit's worth of newer stack declines.
        self.gate_log("main-busy", "nothing ran\n", 900)
        self.gate_log("main-timed-out", "queuekeeper: lane gate reached its limit\n", 901)
        status_, said, found = self.doctor()
        self.assertEqual(status_, 1, said)
        self.assertEqual([f["signal"] for f in found["findings"]], ["no verdict"])
        self.assertIn("2 gates since the last verdict gave none", said)
        self.assertIn("main-timed-out-gate.log, main-busy-gate.log", said)

    def test_a_hold_and_entries_waiting_with_no_worker_are_findings(self):
        self.commit("c", "c")
        self.add("c")
        status_, said, found = self.doctor(working=False)
        self.assertEqual(status_, 1, said)
        self.assertEqual([f["signal"] for f in found["findings"]], ["no worker"])
        self.assertIn("1 entry wait and no worker runs", said)
        mq.Queue(self.repo).hold_file.write_text("for a session: something\n")
        status_, said, found = self.doctor(working=False)
        self.assertEqual([f["signal"] for f in found["findings"]], ["held"])
        self.assertIn("the queue is held for a session: something", said)

    def test_doctor_suggests_a_signed_launcher_only_when_the_waiting_queue_has_no_plist(self):
        self.commit("ready", "ready")
        self.add("ready")
        queue = mq.Queue(self.repo)
        with patch.object(mq.Path, "home", return_value=self.base), patch.object(mq.sys, "platform", "darwin"):
            status_, said, found = self.doctor(working=False)
            self.assertEqual(status_, 1, said)
            remedy, = (finding["remedy"] for finding in found["findings"])
            self.assertIn("`qk queue resume` starts one", remedy)
            self.assertIn("this repository's signed LaunchAgent", remedy)
            self.assertIn("`qk queue launcher-plist`", said)
            self.assertFalse(queue.launcher_file().exists())
            queue.launcher_file().parent.mkdir(parents=True)
            queue.launcher_file().touch()
            status_, said, found = self.doctor(working=False)
            self.assertEqual(status_, 1, said)
            self.assertEqual(found["findings"][0]["remedy"], "`qk queue resume` starts one")
            # With a plist installed, doctor says what it starts the worker from: here one it cannot read.
            self.assertIn("note: what the signed launcher starts the worker from is unknown: its plist could not be "
                          "read", said)

    def test_an_entry_queued_again_unchanged_came_back_and_a_changed_one_did_not(self):
        self.commit("c", "c")
        first = self.add("c")[0]
        mq.remove(mq.Queue(self.repo), first, quiet=True)
        with patch("time.time", return_value=time.time() + 5): again = self.add("c")[0]
        status_, said, found = self.doctor()
        self.assertEqual(status_, 1, said)
        self.assertEqual([f["signal"] for f in found["findings"]], ["came back"])
        self.assertIn(f"{again} holds the very change {first} held, which was taken out", said)
        # The control: the branch, changed, comes back as another change.
        mq.remove(mq.Queue(self.repo), again, quiet=True)
        run(self.repo, "git", "checkout", "-q", "c")
        (self.repo / "c").write_text("fixed")
        run(self.repo, "git", "commit", "-qam", "Fix c")
        with patch("time.time", return_value=time.time() + 10): self.add("c")
        status_, said, _ = self.doctor()
        self.assertEqual(status_, 0, said)

    def test_the_command_line_takes_doctor(self):
        import argparse
        parser = argparse.ArgumentParser()
        mq.add_arguments(parser)
        self.assertEqual(vars(parser.parse_args(["doctor", "--json"])), {"operation": "doctor", "json": True})


class RefusedGates(UnittestGate):
    """The worker blames a gate qk unittest refused before running anything on the one entry that brings the refusal,
    with no rerun and no bisect; with none or several it bisects, and when the same refusal comes again with no entry
    to blame it holds for a session with `qk queue doctor`'s diagnosis (owner's decision, 2026-11-08,
    historical issue 290). These tests run real gates of qk unittest."""
    def queued(self, *branches):
        """Queue branches as an older toolkit did, or the entry of 2026-11-07, before qk land checked them."""
        with patch.object(mq, "checked_before_running"): return self.add(*branches)

    def work_said(self):
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        return said.getvalue()

    def past_the_queue(self, name, content=UNISOLATED):
        """Put a test module on main past the queue, as a hand push might."""
        run(self.repo, "git", "checkout", "-q", "main")
        run(self.repo, "git", "pull", "-q", "origin", "main")
        (self.repo / "tests" / name).write_text(content)
        run(self.repo, "git", "add", f"tests/{name}")
        run(self.repo, "git", "commit", "-qm", "Past the queue")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def test_the_one_entry_a_refusal_names_goes_back_in_one_round_without_a_rerun_or_a_bisect(self):
        self.commit("c", "c")
        self.commit("tests/test_forgot.py", "forgot", UNISOLATED)
        self.commit("tests/test_new.py", "new", ISOLATED)
        ids = self.queued("c", "forgot", "new")
        log = self.work_said()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "failed", "landed"], log)
        self.assertIn("gate ran nothing, as qk unittest refused it before running anything, which no rerun would "
                      "change: queuekeeper unittest: test_forgot.py must import host_isolation", log)
        self.assertIn(f"blaming {ids[1]} (Add tests/test_forgot.py): qk unittest refused gate before running "
                      f"anything, which no rerun would change, and only {ids[1]} brings the refusal, as its tree alone "
                      "is refused so and it changes tests/test_forgot.py: queuekeeper unittest: test_forgot.py must import "
                      "host_isolation", log)
        self.assertIn("sending it back and gating the other 2 at once instead of bisecting", log)
        self.assertNotIn("fail together", log)
        self.assertNotIn("rerunning", log)
        self.assertNotIn("no failed test to rerun alone", log)
        self.assertIn("test_forgot.py must import host_isolation", self.state(ids[1])["why"])
        # Two gates in all: the batch, then the other two at once.
        self.assertEqual(log.count("testing "), 2, log)
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_refusal_two_entries_bring_bisects(self):
        # Each brings a module the one refusal names: no single cause, so the batch bisects, and each half then
        # blames its own.
        self.commit("tests/test_one.py", "one", UNISOLATED)
        self.commit("tests/test_two.py", "two", UNISOLATED)
        self.commit("c", "c")
        ids = self.queued("one", "two", "c")
        log = self.work_said()
        self.assertIn("qk unittest refused gate before running anything, and 2 entries of the batch's 3 bring it "
                      f"({ids[0]}: its tree alone is refused so and it changes tests/test_one.py; {ids[1]}: its tree "
                      "alone is refused so and it changes tests/test_two.py), so no commit is blamed", log)
        self.assertIn("3 commits fail together", log)
        self.assertEqual([self.state(i)["state"] for i in ids], ["failed", "failed", "landed"], log)
        self.assertIsNone(mq.Queue(self.repo).held(), log)

    def test_a_refusal_naming_a_module_two_entries_change_bisects(self):
        self.past_the_queue("test_old.py")
        # At either end of the module, so that neither conflicts with the other.
        self.commit("tests/test_old.py", "one", "# one\n" + UNISOLATED)
        self.commit("tests/test_old.py", "two", UNISOLATED + "# two\n")
        ids = self.queued("one", "two")
        log = self.work_said()
        self.assertIn(f"and 2 entries of the batch's 2 bring it ({ids[0]}: it changes tests/test_old.py; {ids[1]}: "
                      "it changes tests/test_old.py), so no commit is blamed", log)
        self.assertIn("2 commits fail together", log)
        self.assertNotIn("blaming", log.split("fail together")[0])
        # Each half alone then has one entry that changes the module: it goes back, as the rule says.
        self.assertEqual([self.state(i)["state"] for i in ids], ["failed", "failed"], log)

    def refused_by_main(self, beside=True, bisecting=False):
        """Two entries whose every gate main's own module refuses, run until the worker stops: (ids, log, hold).
        bisecting starts the worker mid-bisect, as one that took over from another does (Worker.progress), so that
        the first gate is the bisect's two halves, with no gate before them."""
        # main took a module without the import past the queue: every gate is refused, and no entry is the cause.
        self.past_the_queue("test_old.py")
        self.commit("c", "c")
        self.commit("d", "d")
        ids = self.queued("c", "d")
        with contextlib.ExitStack() as halves:
            # Both halves on this Mac, as BothHalves gates them, since the fixture has no other Mac; or one at a time.
            for name, value in ((("apart", BOTH_HERE), ("BESIDE_POLL", 0.02), ("offerable", lambda config, lanes: None)) if beside
                                else (("offerable", lambda config, lanes: "a test says so"),)):
                halves.enter_context(patch.object(mq, name, value))
            if bisecting:
                real = mq.Worker.__init__
                def taken_over(worker, queue, progress=None):
                    real(worker, queue, {"limit": 1, "suspects": 2} if type(worker) is mq.Worker else progress)
                halves.enter_context(patch.object(mq.Worker, "__init__", taken_over))
            log = self.work_said()
        if not bisecting:
            self.assertIn("qk unittest refused gate before running anything, and no entry of the batch's 2 brings it, "
                          "so no commit is blamed", log)
            self.assertIn("2 commits fail together", log)
        # Nobody was sent back on a refusal no entry brings.
        self.assertEqual([self.state(i)["state"] for i in ids], ["queued", "queued"], log)
        held = mq.Queue(self.repo).held()
        self.assertIsNotNone(held, log)
        return ids, log, held

    def test_a_refusal_no_entry_brings_in_both_halves_of_a_bisect_holds_for_a_session_with_the_diagnosis(self):
        ids, log, held = self.refused_by_main()
        self.assertIn("qk unittest refused this gate and the bisect's newer half beside it before running anything", held)
        self.assertEqual(log.count("testing "), 3, log)  # the batch, then its two halves at once
        self.check_hold(ids, log, held)

    def test_the_same_refusal_in_both_halves_with_no_gate_before_holds_and_sends_back_no_lone_half(self):
        # Each half is one entry, which a refusal no entry brings would otherwise send back as a lone failure.
        ids, log, held = self.refused_by_main(bisecting=True)
        self.assertIn("qk unittest refused this gate and the bisect's newer half beside it before running anything", held)
        self.assertIn("newer half: qk unittest refused gate before running anything, and no entry of the batch's 1 "
                      "brings it", log)
        self.assertIn("queue: held: for a session, not the owner: qk unittest refused this gate and the bisect's older "
                      "half beside it", log)
        self.assertEqual(log.count("testing "), 2, log)  # the two halves at once, and nothing after
        self.check_hold(ids, log, held)

    def test_a_refusal_no_entry_brings_in_two_gates_in_a_row_holds_for_a_session(self):
        ids, log, held = self.refused_by_main(beside=False)
        self.assertIn("qk unittest refused this gate and the gate before it before running anything", held)
        self.assertEqual(log.count("testing "), 2, log)
        self.check_hold(ids, log, held)

    def check_hold(self, ids, log, held):
        self.assertTrue(held.startswith("for a session, not the owner: qk unittest refused this gate and "), held)
        self.assertIn("the same way, and no one entry of the batch brings the refusal", held)
        self.assertIn("test_old.py must import host_isolation", held)
        self.assertIn("qk queue doctor: refused gates: ", held)
        self.assertIn("no waiting entry's tree alone is refused so", held)
        self.assertIn(f"queue: held: {held}", log)
        self.assertEqual([self.state(i)["state"] for i in ids], ["queued", "queued"], log)
        with contextlib.redirect_stdout(io.StringIO()) as status_:
            mq.status(self.repo)
        self.assertIn("qk queue doctor: refused gates: ", status_.getvalue())

    def test_a_refusal_that_names_no_module_blames_nobody(self):
        worker = mq.Worker(mq.Queue(self.repo))
        self.commit("c", "c")
        ids = self.queued("c")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            blamed, unblamed = worker.blame_refusal([self.state(ids[0])], "gate",
                                                    "queuekeeper unittest: something else; nothing ran", self.config())
        self.assertIn("the refusal names no test module, so no commit is blamed", said.getvalue())
        self.assertIsNone(blamed)
        self.assertEqual(unblamed["line"], "queuekeeper unittest: something else; nothing ran")

    def test_the_same_refusal_from_two_checkouts_is_one(self):
        self.assertEqual(mq.refusal_key(REFUSED_LINE), mq.refusal_key(REFUSED_LINE.replace("/queue/checkout",
                                                                                            "/elsewhere/beside")))
        self.assertNotEqual(mq.refusal_key(REFUSED_LINE), mq.refusal_key(REFUSED_LINE.replace("test_forgot",
                                                                                               "test_other")))


# A gate whose every test passes, as qk unittest says it, though the lane fails after them (vocaro/queuekeeper#290):
# with a file named teardown in its tree it exits 1, and when its tests' definitions number fewer than baseline says,
# it says the count as qk run's count history does and exits 2, as the gate of 2026-11-19 on worker did. A file named
# excused holds what the count history says instead of a fall that is explained, which fails nothing: the lane then
# exits 1, as for a teardown (vocaro/queuekeeper#727). Each run adds a line to the counter whose path follows the command.
PASSING_UNITTEST = """import pathlib, sys
with open(sys.argv[-1], "a") as counter: counter.write("x")
count = sum(path.read_text().count("def test") for path in pathlib.Path("tests").glob("test*.py"))
if pathlib.Path("skipall").exists(): count -= 1
print(f"queuekeeper unittest: {count} tests (0 skipped) in 1 processes, 1 at a time, 0.1s: OK")
baseline, excused = int(pathlib.Path("baseline").read_text()), pathlib.Path("excused")
if count < baseline:
    fall = (f"queuekeeper: gate executed {count} tests, {baseline - count} fewer than the {baseline} its last passing "
            "whole run on Fixture-Mac executed at 0123456789ab (gate.json)")
    if excused.exists():
        print(fall + excused.read_text(), file=sys.stderr)
        sys.exit(1)
    print(fall + ". If tests were removed on purpose, add the trailer `Tests-Removed: gate` to a commit after "
          "0123456789ab", file=sys.stderr)
    sys.exit(2)
sys.exit(1 if pathlib.Path("teardown").exists() else 0)
"""


TWO_TESTS = "import unittest\nimport host_isolation\n\nclass T(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n"


class PassingTestsFailedGate(Fixture):
    """A gate whose lane fails though qk unittest's verdict is OK is never bisected, since it names no failed test to
    find (vocaro/queuekeeper#290): a count too low goes back to the one entry that removes tests, or holds at once with
    none, and any other cause is no verdict, run again within queue.noVerdictRuns."""
    def setUp(self):
        super().setUp()
        config = self.config()
        config["lanes"]["gate"] = {"command": ["python3", "tools/qk", "unittest", "-s", "tests", "-v",
                                               str(self.counter)]}
        for name, content in (("tools/qk", PASSING_UNITTEST), ("tests/host_isolation.py", ""),
                              ("tests/test_one.py", ISOLATED), ("tests/test_two.py", TWO_TESTS), ("baseline", "3")):
            (self.repo / name).parent.mkdir(exist_ok=True)
            (self.repo / name).write_text(content)
        run(self.repo, "git", "add", ".")
        self.publish(config, "Gate on a qk unittest whose tests pass")

    def removal(self, path, branch):
        """A commit of its own on a new branch that deletes path."""
        run(self.repo, "git", "fetch", "-q", "origin")
        run(self.repo, "git", "checkout", "-q", "-B", branch, "origin/main")
        run(self.repo, "git", "rm", "-q", path)
        run(self.repo, "git", "commit", "-qm", f"Remove {path}")

    def queued(self, *branches):
        with patch.object(mq, "checked_before_running"): return self.add(*branches)

    def work_said(self):
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        return said.getvalue()

    def test_a_count_too_low_goes_back_to_the_one_entry_that_removes_tests_without_a_bisect(self):
        self.commit("c", "c")
        self.removal("tests/test_two.py", "drop")
        self.commit("tests/test_three.py", "more", ISOLATED)
        ids = self.queued("c", "drop", "more")
        log = self.work_said()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "failed", "landed"], log)
        self.assertIn("gate failed with every test passing, as it ran too few: gate executed 2 tests, 1 fewer than the "
                      "3 its last passing whole run", log)
        self.assertIn(f"blaming {ids[1]} (Remove tests/test_two.py): gate ran too few tests, though every test it ran "
                      f"passed, and only {ids[1]} removes tests from its suite (2 test definitions, from "
                      "tests/test_two.py), which no rerun would change", log)
        why = self.state(ids[1])["why"]
        self.assertEqual(why.count("Tests-Removed: gate"), 1, why)
        self.assertIn("No failed test is named", why)
        self.assertNotIn("could not be determined", why)
        self.assertNotIn(": bisecting", log)
        self.assertNotIn("fail together", log)
        # The batch, then the other two at once.
        self.assertEqual(self.gates(), 2, log)
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_count_too_low_that_no_entry_removes_holds_at_once_and_sends_back_nobody(self):
        self.commit("c", "c")
        self.commit("skipall", "skip")
        ids = self.queued("c", "skip")
        log = self.work_said()
        self.assertEqual([self.state(i)["state"] for i in ids], ["queued", "queued"], log)
        self.assertEqual(self.gates(), 1, log)
        held = mq.Queue(self.repo).held()
        self.assertTrue(held.startswith("for a session, not the owner: gate ran too few tests, though every test it "
                                        "ran passed, and no entry of the batch's 2 removes tests"), held)
        self.assertIn("gate executed 2 tests, 1 fewer than the 3", held)
        self.assertIn("No entry is sent back", held)
        self.assertNotIn(": bisecting", log)

    def test_any_other_failure_after_passing_tests_is_no_verdict_and_sends_back_at_the_bound(self):
        self.commit("c", "c")
        self.commit("teardown", "teardown")
        ids = self.queued("c", "teardown")
        log = self.work_said()
        self.assertIn("gate failed though qk unittest's verdict was OK, so its tests gave no verdict", log)
        self.assertIn(f"run 1 of at most {mq.NO_VERDICT_RUNS}", log)
        self.assertNotIn(": bisecting", log)
        self.assertNotIn("fail together", log)
        self.assertEqual([self.state(i)["state"] for i in ids], ["failed", "failed"], log)
        self.assertEqual(self.gates(), mq.NO_VERDICT_RUNS, log)
        self.assertIsNone(mq.Queue(self.repo).held())
        why = self.state(ids[0])["why"]
        self.assertIn(f"the lanes gave no verdict in {mq.NO_VERDICT_RUNS} runs in a row", why)
        self.assertIn("gate failed though qk unittest's verdict was OK", why)

    def assert_no_verdict_beside(self, excuse, removes):
        """A gate that says excuse of its count and fails after its tests passed gives no verdict and runs again, to the
        bound, with no entry blamed and no hold (vocaro/queuekeeper#727); removes, whether an entry removes the tests."""
        self.commit("c", "c")
        if removes: self.removal("tests/test_two.py", "drop")
        else: self.commit("skipall", "drop")
        (self.repo / "excused").write_text(excuse)
        run(self.repo, "git", "add", "excused")
        run(self.repo, "git", "commit", "-q", "--amend", "--no-edit")
        ids = self.queued("c", "drop")
        log = self.work_said()
        self.assertIn("gate failed though qk unittest's verdict was OK, so its tests gave no verdict", log)
        self.assertNotIn("too few", log)
        self.assertNotIn("blaming", log)
        self.assertNotIn(": bisecting", log)
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(self.gates(), mq.NO_VERDICT_RUNS, log)
        for identifier in ids:
            why = self.state(identifier)["why"]
            self.assertIn(f"the lanes gave no verdict in {mq.NO_VERDICT_RUNS} runs in a row", why)
            self.assertNotIn("too few", why)

    def test_a_fall_that_a_trailer_excuses_is_not_why_the_gate_failed(self):
        self.assert_no_verdict_beside(", which a commit since says with Tests-Removed: gate", removes=True)

    def test_a_fall_that_mains_own_count_explains_is_not_why_the_gate_failed(self):
        self.assert_no_verdict_beside(", which main's own count explains: mac-b's whole run passed at 89abcdef0123 "
                                      "(gate.json), executing 2 and skipping 0, after 89abcdef0123 Remove a test",
                                      removes=False)


# A lane that is no qk unittest, whose tests all passed, and whose count is short as qk run says it
# (vocaro/queuekeeper#446): with a file named short in its tree it exits 2 as the count check does, held to the pass
# at the commit that published the lane, and with one named moved it adds that main took commits since.
SHORT_COUNT_LANE = """import pathlib, subprocess, sys
with open(sys.argv[-1], "a") as counter: counter.write("x")
if pathlib.Path("short").exists():
    baseline = subprocess.run(["git", "log", "-1", "--format=%h", "--grep=Gate on a lane that counts"],
                              capture_output=True, text=True).stdout.strip()
    moved = (". Since that run main took 1 commit (89abcdef0123 Change the tests), none of which says "
             "Tests-Removed: gate" if pathlib.Path("moved").exists() else "")
    print("queuekeeper: gate executed 5296 tests, 18 fewer than the 5314 its last passing whole run on mac-a executed "
          f"at {baseline} (gate.json){moved}. If tests were removed on purpose, add the trailer "
          "`Tests-Removed: gate` to a commit after " + baseline, file=sys.stderr)
    sys.exit(2)
"""


SWIFT_TESTS = "final class AppTests: XCTestCase {\n    func testOne() {}\n    func testTwo() {}\n    func testThree() {}\n}\n"


SWIFT_FEWER = "final class AppTests: XCTestCase {\n    func testOne() {}\n}\n"


class CountFellSinceBaselineGate(Fixture):
    """A gate whose count is short of a pass main has moved on from holds the queue, and sends back no entry, only when
    the sources show that main removed tests and no entry did (vocaro/queuekeeper#446); with an entry that removes
    tests, or none that does, it is blamed or bisected as any failed gate."""
    def setUp(self):
        super().setUp()
        config = self.config()
        config["lanes"]["gate"] = {"command": ["python3", "tools/gate.py", str(self.counter)]}
        (self.repo / "tools").mkdir(exist_ok=True)
        (self.repo / "tools/gate.py").write_text(SHORT_COUNT_LANE)
        (self.repo / "Tests").mkdir(exist_ok=True)
        (self.repo / "Tests/AppTests.swift").write_text(SWIFT_TESTS)
        (self.repo / "Tests/MoreTests.swift").write_text(SWIFT_TESTS)
        run(self.repo, "git", "add", ".")
        self.publish(config, "Gate on a lane that counts")

    def main_takes(self, removes, message="Change the tests"):
        """A commit on main, which removes tests from one file when removes, and marks that main moved."""
        run(self.repo, "git", "fetch", "-q", "origin")
        run(self.repo, "git", "checkout", "-q", "-B", "work", "origin/main")
        (self.repo / "moved").write_text("moved")
        if removes: (self.repo / "Tests/MoreTests.swift").write_text(SWIFT_FEWER)
        run(self.repo, "git", "add", ".")
        run(self.repo, "git", "commit", "-qm", message)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def entry_short(self, branch, removes):
        """An entry that makes the gate's count short, and removes tests from one file when removes."""
        run(self.repo, "git", "fetch", "-q", "origin")
        run(self.repo, "git", "checkout", "-q", "-B", branch, "origin/main")
        (self.repo / "short").write_text("short")
        if removes: (self.repo / "Tests/AppTests.swift").write_text(SWIFT_FEWER)
        run(self.repo, "git", "add", ".")
        run(self.repo, "git", "commit", "-qm", f"Entry {branch}")

    def queued(self, *branches):
        with patch.object(mq, "checked_before_running"): return self.add(*branches)

    def work_said(self):
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        return said.getvalue()

    def test_a_short_count_that_main_removed_and_no_entry_did_holds_and_sends_back_nobody(self):
        self.main_takes(removes=True)
        self.commit("c", "c")
        self.entry_short("short", removes=False)
        ids = self.queued("c", "short")
        log = self.work_said()
        self.assertEqual([self.state(i)["state"] for i in ids], ["queued"] * 2, log)
        self.assertEqual(self.gates(), 1, log)
        held = mq.Queue(self.repo).held()
        self.assertTrue(held.startswith("for a session, not the owner: gate ran too few tests, though every test it ran "
                                        "passed, and the commits main took since the count it is held to remove test "
                                        "definitions while no entry of the batch's 2 does"), held)
        self.assertIn("gate executed 5296 tests, 18 fewer than the 5314", held)
        self.assertIn("No entry is sent back", held)
        self.assertNotIn(": bisecting", log)

    def test_an_entry_that_removes_tests_with_no_trailer_is_sent_back_though_main_moved_too(self):
        for main_removes in (False, True):
            with self.subTest(main_removes=main_removes):
                self.main_takes(removes=main_removes)
                self.entry_short(f"short{main_removes}", removes=True)
                [entry] = self.queued(f"short{main_removes}")
                self.work_said()
                self.assertEqual(self.state(entry)["state"], "failed")
                self.assertIsNone(mq.Queue(self.repo).held())
                # As vocaro/queuekeeper#718 saw it: no path that weighs the count blamed it, so the facts say it.
                self.assert_says_the_count(entry)

    def assert_says_the_count(self, identifier):
        """The send-back of identifier, and the message of its `qk queue result --json`, give the count and the remedy."""
        why = self.state(identifier)["why"]
        self.assertIn("but the lane ran too few tests: gate executed 5296 tests, 18 fewer than the 5314", why)
        self.assertIn("add the trailer `Tests-Removed: gate`", why)
        self.assertNotIn("Which tests failed could not be determined", why)
        self.assertEqual(agent_results.lookup(mq.Queue(self.repo), identifier)["failure"]["message"], why)

    def test_a_short_count_that_neither_main_nor_an_entry_removed_is_blamed_as_any_failure(self):
        self.main_takes(removes=False)
        self.commit("c", "c")
        self.entry_short("short", removes=False)
        ids = self.queued("c", "short")
        log = self.work_said()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "failed"], log)
        self.assert_says_the_count(ids[1])  # an entry that shared its round is told the same, once the bisect finds it
        self.assertNotIn("holding", log)
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_group_in_which_another_lane_failed_too_is_blamed_as_any_failure(self):
        self.main_takes(removes=True)
        self.entry_short("short", removes=False)
        [entry] = self.queued("short")
        read = mq.Worker.read_group
        def two_failed(worker, *args, **kwargs):
            found = read(worker, *args, **kwargs)
            worker.group_failed = ["ios-tests", "mac-tests"]
            return found
        with patch.object(mq.Worker, "read_group", two_failed): self.work_said()
        self.assertEqual(self.state(entry)["state"], "failed")
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_git_error_leaves_the_failure_as_it_was(self):
        self.main_takes(removes=True)
        self.entry_short("short", removes=False)
        [entry] = self.queued("short")
        with patch.object(mq.Worker, "net_removed", side_effect=subprocess.CalledProcessError(128, "git")):
            self.work_said()
        self.assertEqual(self.state(entry)["state"], "failed")
        self.assertIsNone(mq.Queue(self.repo).held())


# A stand-in smoke lane, run by the real qk run with the Apple plugin. Each gate takes the next word of the fixture's
# plan file: pass passes; crash fails its one test with XCTest's SpringBoard crash and leaves the simulator's crash
# report in the fixture's reports folder; uncorroborated fails so with no report; mixed adds a test that failed an
# assertion (vocaro/queuekeeper#12).
CRASHING_LANE = """import datetime, json, os, sys, time
from pathlib import Path
base = Path(os.environ["QUEUEKEEPER_FIXTURE_BASE"])
with (base / "gates").open("a") as counter: counter.write("x")
run = len((base / "gates").read_text())
plan = (base / "plan").read_text().split() if (base / "plan").exists() else []
mode = plan[run - 1] if run <= len(plan) else "pass"
if mode == "pass": sys.exit(0)
udid = "6A1B2C3D-0000-4000-8000-00000000ABCD"
tests = [{"test": "ReadingTests/testRelaunch()", "outcome": "failed", "seconds": 3.0,
          "issues": [{"message": "Critical process SpringBoard crashed in (null)"}]}]
if mode == "mixed":
    tests.append({"test": "ReadingTests/testScroll()", "outcome": "failed", "seconds": 1.0,
                  "issues": [{"message": "XCTAssertEqual failed: (1) is not equal to (2)"}]})
kept = Path(os.environ["QUEUEKEEPER_RESULTS_DIR"]) / "simulator-tests"
kept.mkdir(parents=True, exist_ok=True)
(kept / "smoke.json").write_text(json.dumps({"run": "smoke", "keptBy": "qk simulator-tests", "status": 65,
    "summary": {"devicesAndConfigurations": [{"device": {"deviceId": udid}}]}, "tests": tests}))
if mode != "uncorroborated":
    stamp = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S.%f %z")
    (base / "reports" / f"SpringBoard-{run}.ips").write_text(
        json.dumps({"app_name": "SpringBoard", "timestamp": stamp}) + "\\n"
        + json.dumps({"procName": "SpringBoard", "coalitionName": "com.apple.CoreSimulator.SimDevice." + udid}))
for test in tests: print("Test Case '-[" + test["test"].replace("/", " ").replace("()", "") + "]' failed (1.000 seconds).")
sys.exit(65)
"""


EMULATOR_CRASH = """from queuekeeper import plugins


def crash(results, log, began, ended):
    if "systemui died" not in log: return None
    return {"words": "systemui crashed", "process": "systemui", "device": "emulator-5554", "deviceKind": "emulator",
            "report": "tombstone", "captured": began, "tests": []}


def register():
    plugins.SYSTEM_CRASHES.append(crash)
"""


EMULATOR_LANE = """import os, sys
from pathlib import Path
base = Path(os.environ["QUEUEKEEPER_FIXTURE_BASE"])
with (base / "gates").open("a") as counter: counter.write("x")
if len((base / "gates").read_text()) == 1:
    print("systemui died")
    sys.exit(1)
"""


class SystemProcessCrash(Fixture):
    """The owner's decision on vocaro/queuekeeper#12: a gate lane whose only failures are a simulator's SpringBoard
    crash, corroborated by its crash report, gives no verdict and gates again once; a second such crash at the same
    commit holds the queue for a session; anything less stays a failure."""

    def gated(self, *plan):
        config = self.config()
        config["plugins"] = ["queuekeeper_apple"]
        config["lanes"]["gate"]["command"] = ["python3", "-c", CRASHING_LANE]
        self.publish(config)
        (self.base / "plan").write_text(" ".join(plan))
        reports = self.base / "reports"
        reports.mkdir()
        self.commit("a", "a")
        [identifier] = self.add("a")
        with patch.dict(os.environ, {"QUEUEKEEPER_DIAGNOSTIC_REPORTS": str(reports)}), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.work()
        return identifier, said.getvalue()

    def crashes(self):
        return events.read(mq.Queue(self.repo).directory, kinds=["gate.system-crash"])

    def test_a_corroborated_crash_gates_again_and_lands(self):
        identifier, said = self.gated("crash", "pass")
        self.assertEqual(self.gates(), 2)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "landed", said)
        self.assertIsNone(mq.Queue(self.repo).held())
        [crash] = entry["systemCrashes"]
        self.assertEqual((crash["lane"], crash["process"], crash["simulator"]),
                         ("gate", "SpringBoard", "6A1B2C3D-0000-4000-8000-00000000ABCD"))
        self.assertEqual(crash["report"], str(self.base / "reports" / "SpringBoard-1.ips"))
        self.assertEqual((crash["device"], crash["deviceKind"]), ("6A1B2C3D-0000-4000-8000-00000000ABCD", "simulator"))
        self.assertIn("gates again once the Mac settles", said)
        self.assertEqual(len(self.crashes()), 1)
        self.assertEqual(agent_results.entry_result(mq.Queue(self.repo), entry)["systemCrashes"], [crash])

    def test_a_second_crash_at_the_same_commit_holds_for_a_session(self):
        identifier, said = self.gated("crash", "crash", "pass")
        self.assertEqual(self.gates(), 2, said)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "queued", said)
        first, second = entry["systemCrashes"]
        self.assertEqual(first["tree"], second["tree"])
        held = mq.Queue(self.repo).held()
        self.assertTrue(held.startswith("for a session, not the owner: gate failed at "), held)
        self.assertIn("a second time for that lane and commit", held)
        for report in ("SpringBoard-1.ips", "SpringBoard-2.ips"): self.assertIn(report, held)
        with contextlib.redirect_stdout(io.StringIO()) as doctor:
            self.assertEqual(mq.doctor(self.repo), 1)
        self.assertIn("only because a simulator's system process crashed", doctor.getvalue())
        self.assertEqual(len(self.crashes()), 2)

    def test_a_crash_from_another_platform_is_reported_and_counted(self):
        # The crash of an emulator's process, as a plugin of another platform than Apple's would report it
        # (vocaro/queuekeeper#648): the lane writes no result the Apple plugin keeps.
        kit = self.base / "kit"
        kit.mkdir()
        (kit / "emulator_crash.py").write_text(EMULATOR_CRASH)
        config = self.config()
        config["plugins"] = [{"module": "emulator_crash", "path": str(kit)}]
        config["lanes"]["gate"]["command"] = ["python3", "-c", EMULATOR_LANE]
        self.publish(config)
        self.commit("a", "a")
        [identifier] = self.add("a")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.work()
        entry = self.state(identifier)
        self.assertEqual((self.gates(), entry["state"]), (2, "landed"), said.getvalue())
        [crash] = entry["systemCrashes"]
        self.assertEqual((crash["process"], crash["deviceKind"], crash["device"]),
                         ("systemui", "emulator", "emulator-5554"))
        self.assertNotIn("simulator", crash)
        self.assertIn("because the emulator emulator-5554's systemui crashed", said.getvalue())
        self.assertIn("systemui crashed on the emulator emulator-5554", mq.describe(entry))
        [event] = self.crashes()
        self.assertIn("crashed on the emulator emulator-5554", events.words(event))

    def test_a_crash_kept_before_the_device_was_named_is_still_read(self):
        # A receipt, a queue entry and a journal line from before vocaro/queuekeeper#648 name a simulator alone.
        older = {"lane": "gate", "commit": "a" * 40, "process": "SpringBoard", "simulator": "OLD", "mac": "m",
                 "report": "r.ips"}
        receipt = {"systemCrash": older}
        with patch.object(mq, "gate_fault_receipt", return_value=receipt):
            found = mq.gate_system_crash(None, None, None, None)
        self.assertEqual((found["device"], found["deviceKind"], found["simulator"]), ("OLD", "simulator", "OLD"))
        self.assertIn("crashed on the simulator OLD", events.words({**older, "kind": "gate.system-crash", "time": 0}))
        entry = {"id": "e", "state": "queued", "subject": "s", "systemCrashes": [older]}
        self.assertIn("SpringBoard crashed on the simulator OLD on m", mq.describe(entry))

    def test_a_crash_on_another_kind_of_device_is_read_and_one_that_names_none_is_not(self):
        crash = {"process": "systemui", "device": "emulator-5554", "deviceKind": "emulator"}
        for receipt, found in (({"systemCrash": crash}, crash), ({"systemCrash": {"process": "systemui"}}, None)):
            with patch.object(mq, "gate_fault_receipt", return_value=receipt):
                self.assertEqual(mq.gate_system_crash(None, None, None, None), found)
        self.assertIn("crashed on the emulator emulator-5554",
                      events.words({**crash, "kind": "gate.system-crash", "time": 0}))

    def test_a_crash_message_with_no_crash_report_stays_failed(self):
        identifier, said = self.gated("uncorroborated", "pass")
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed", said)
        self.assertNotIn("systemCrashes", entry)
        self.assertNotIn("noVerdict", entry)
        self.assertEqual(self.crashes(), [])

    def test_a_crash_beside_another_failure_stays_failed(self):
        identifier, said = self.gated("mixed", "pass")
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed", said)
        self.assertNotIn("systemCrashes", entry)
        self.assertEqual(self.crashes(), [])


class LanePython(Fixture):
    """The python3 that a worker's lanes meet when the PATH of the shell that started the worker puts an older one
    first, as a Codex shell's did with Xcode's 3.9.6 (vocaro/queuekeeper#441)."""

    def setUp(self):
        super().setUp()
        # One case deletes the link to check recovery. Give each fixture its own link so split processes
        # cannot remove another test's interpreter between choosing it and running a lane.
        self.enterContext(patch.object(tempfile, "tempdir", str(self.base)))
        self.enterContext(patch.object(mq, "LANE_PYTHONS", {}))

    def stand_in(self, name, version, ok):
        folder = Path(tempfile.mkdtemp(prefix="lane-python-"))
        self.addCleanup(shutil.rmtree, folder, True)
        host_isolation.executable(folder / name, f"#!/bin/sh\necho {version}\nexit {0 if ok else 1}\n")
        return str(folder)

    def with_path(self, *folders):
        # The tools the worker runs follow, as they are first found.
        path = os.pathsep.join([*folders, os.environ["PATH"]])
        patcher = patch.dict(os.environ, {"PATH": path})
        patcher.start()
        self.addCleanup(patcher.stop)
        return path

    def lane_version(self):
        done = subprocess.run(["python3", "-c", "import sys; print(sys.version_info >= (3, 14))"],
                              capture_output=True, text=True, env=mq.environment())
        return done.stdout.strip()

    def test_an_older_python3_first_on_the_path_is_replaced_for_the_lanes_by_a_supported_one(self):
        old = self.stand_in("python3", "3.9.6", False)
        self.with_path(old)
        self.assertEqual(self.lane_version(), "True")
        self.assertNotEqual(mq.environment()["PATH"].split(os.pathsep)[0], old)
        self.assertEqual(mq.environment()["PATH"].split(os.pathsep)[1], old)

    def test_a_folder_with_python314_and_no_python3_still_supplies_one(self):
        old = self.stand_in("python3", "3.9.6", False)
        self.with_path(old)
        with patch.object(mq.sys, "executable", str(Path(shutil.which("python3.14") or mq.sys.executable))):
            folder = mq.environment()["PATH"].split(os.pathsep)[0]
        self.assertNotEqual(folder, old)
        self.assertTrue(os.access(Path(folder) / "python3", os.X_OK))

    def test_a_python3_that_is_supported_leaves_the_path_as_it_is(self):
        new = self.stand_in("python3", "3.15.2", True)
        path = self.with_path(new)
        self.assertEqual(mq.environment()["PATH"], path)

    def test_an_older_python3_of_an_activated_environment_or_one_too_slow_to_answer_stands(self):
        old = self.stand_in("python3", "3.9.6", False)
        path = self.with_path(old)
        with patch.dict(os.environ, {"VIRTUAL_ENV": old}): self.assertEqual(mq.environment()["PATH"], path)
        mq.LANE_PYTHONS.clear()
        with patch.object(mq, "python_version", return_value=(None, None)):
            self.assertEqual(mq.environment()["PATH"], path)
        # Asked again once it can answer.
        self.assertNotEqual(mq.environment()["PATH"], path)

    def test_a_link_cleaned_out_of_the_temporary_folder_is_made_again(self):
        self.with_path(self.stand_in("python3", "3.9.6", False))
        link = Path(mq.environment()["PATH"].split(os.pathsep)[0]) / "python3"
        link.unlink()
        self.assertEqual(self.lane_version(), "True")

    def test_no_supported_python3_holds_the_queue_for_a_session_and_returns_no_entry(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        old = self.stand_in("python3", "3.9.6", False)
        self.with_path(old)
        with patch.object(mq, "python_version", lambda path: (False, "3.9.6")), patch("builtins.print"):
            self.assertEqual(self.work(), 1)
        held = mq.Queue(self.repo).held()
        self.assertIn(f"{old}/python3 is Python 3.9.6", held)
        self.assertTrue(held.startswith("for a session, not the owner: "), held)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertEqual(self.gates(), 0)


class PreflightLaneInRounds(Fixture):
    """A project's own preflight lane, listed in queue.preflight, which the queue runs first in a round: unadmitted and,
    when it does not end in time, through qk run, as any lane (vocaro/queuekeeper#169). A project that lists none has
    none, a lane named spelling among them (vocaro/queuekeeper#69)."""
    CHECK = ["python3", "check.py"]
    RUN = ["python3", "scripts/qk", "run", "check"]

    def setUp(self):
        super().setUp()
        self.preflight_check()

    def rounds(self):
        said = []
        with patch.object(mq.Worker, "say", lambda _, words: said.append(words)): self.work()
        return said

    @contextlib.contextmanager
    def lanes_run(self, check=None):
        """The commands the worker starts, in a list, each run as it would be, or, for the preflight lane through
        qk run, exiting check when that is given."""
        started, real = [], mq.processes.run
        def recorded(command, **options):
            started.append(list(command))
            return check if check is not None and list(command) == self.RUN else real(command, **options)
        with patch.object(mq.processes, "run", recorded): yield started

    def test_a_code_batch_runs_its_preflight_lane_unadmitted_and_the_gate_through_qk_run(self):
        self.commit("fix", "fix", content="a clean point\n")
        [identifier] = self.add("fix")
        with self.lanes_run() as started: said = self.rounds()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(started[:2], [self.CHECK, ["python3", "scripts/qk", "run", "gate"]])
        self.assertNotIn(self.RUN, started)
        self.assertIn("check exited 0 in the queue's checkout, unadmitted, as a check that takes seconds", said)

    def test_a_check_that_does_not_end_in_time_is_a_lane_qk_run_admits_and_places(self):
        self.commit("fix", "fix", content="a clean point\n")
        [identifier] = self.add("fix")
        with patch.object(mq.Worker, "quick", return_value=None), self.lanes_run() as started: said = self.rounds()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(started[:2], [self.RUN, ["python3", "scripts/qk", "run", "gate"]])
        self.assertNotIn(self.CHECK, started)
        # The project's own lane, so the round names no toolkit check in its place.
        self.assertFalse(any("runs the toolkit's" in words for words in said), said)
        # The round says where it ran, as it does of a lane, from the receipt qk run wrote once it was admitted.
        self.assertTrue(any(words.startswith("check exited 0 on this Mac (") for words in said), said)

    def test_an_ungated_landing_runs_it_and_not_the_gate(self):
        self.commit("fix", "fix", content="a clean point\n")
        with patch.object(mq.Queue, "start"), patch("builtins.print"):
            mq.add(self.repo, "fix", no_gate=True, why="an emergency")
        with self.lanes_run() as started: self.rounds()
        self.assertIn("fix", self.main_files())
        self.assertIn(self.CHECK, started)
        self.assertNotIn(self.RUN, started)
        self.assertEqual(self.gates(), 0)

    def test_a_docs_only_batch_runs_it_before_its_own_lanes(self):
        config = self.config()
        config["lanes"]["docs"] = {"command": ["python3", "-c", "pass"]}
        config["queue"]["unread"] = {"paths": {"doc/": "no code lane reads it"}, "defaults": False}
        self.publish(config, "Declare the docs-only lanes")
        self.commit("doc/a.md", "fix", content="a clean point\n")
        [identifier] = self.add("fix")
        with self.lanes_run() as started: self.rounds()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.state(identifier)["docsOnly"], ["check", "docs"])
        # The preflight lane runs unadmitted in a docs-only batch, and the project's own docs lane through qk run
        # (historical issue 394).
        self.assertEqual(started[:2], [self.CHECK, ["python3", "scripts/qk", "run", "docs"]])
        self.assertEqual(self.gates(), 0)

    def test_a_lane_named_spelling_that_queue_preflight_does_not_list_runs_only_where_the_gate_names_it(self):
        """vocaro/queuekeeper#69: a lane's name says nothing of when it runs. A project with no queue.preflight and a
        lane named spelling, which the queue once ran first by its name, runs only its gate."""
        own, own_status = self.base / "own-spelling", self.base / "own-status"
        config = self.config()
        config["lanes"]["spelling"] = {"command": ["python3", "lane.py", str(own), str(own_status)]}
        del config["queue"]["preflight"]
        self.publish(config, "A spelling lane the queue does not list")
        self.assertEqual(mq.lanes_of(self.config()), ["gate"])
        self.assertEqual(mq.ungated_lanes(self.config()), [])
        self.commit("fix", "fix", content=FLAGGED)
        [identifier] = self.add("fix", checked=False)
        with self.lanes_run() as started: said = self.rounds()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIn(["python3", "scripts/qk", "run", "gate"], started)
        self.assertFalse([command for command in started if command[-1] in ("spelling", "check") or command == self.CHECK],
                         started)
        self.assertFalse(own.exists())
        self.assertEqual(self.gates(), 1)
        self.assertFalse(any(words.startswith(("spelling", "check")) for words in said), said)

    def test_no_admission_or_no_measurement_is_no_verdict_and_sends_back_at_the_limit(self):
        for status in (mq.resources.BUSY, mq.lane_results.UNMEASURED, mq.remote.MISCONFIGURED):
            with self.subTest(status=status):
                self.commit(f"fix{status}", f"fix{status}", content=FLAGGED)
                [identifier] = self.add(f"fix{status}", checked=False)
                # The admitted run, which alone can say so: the check did not end unadmitted in time.
                with patch.object(mq.Worker, "quick", return_value=None), self.lanes_run(check=status) as started, \
                        patch("builtins.print"): self.rounds()
                self.assertEqual(self.state(identifier)["state"], "failed")
                self.assertEqual(self.gates(), 0)
                self.assertNotIn(f"fix{status}", self.main_files())
                self.assertEqual(started.count(self.RUN), mq.NO_VERDICT_RUNS)
                self.assertIn(f"the lanes gave no verdict in {mq.NO_VERDICT_RUNS} runs in a row, the last with exit "
                              f"{status}", self.state(identifier)["why"])
                mq.remove(mq.Queue(self.repo), identifier, quiet=True)


    def test_a_clean_batch_passes_the_preflight_lane_and_then_the_gate(self):
        self.commit("fix", "fix", content="a clean point\n")
        [identifier] = self.add("fix")
        said = self.rounds()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        self.assertIn("check exited 0 in the queue's checkout, unadmitted, as a check that takes seconds", said)
        logs = sorted(path.name for path in mq.Queue(self.repo).logs.glob("*.log"))
        self.assertTrue(any(name.endswith("-check.log") for name in logs), logs)

    def test_a_finding_fails_before_the_gate(self):
        self.commit("fix", "fix", content=FLAGGED)
        [identifier] = self.add("fix", checked=False)
        with self.lanes_run() as started: self.rounds()
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertEqual(self.gates(), 0)
        self.assertNotIn("fix", self.main_files())
        self.assertNotIn(self.RUN, started)
        # The check ran once more, on origin/main alone, which passes it: the entry is what fails (#180).
        self.assertEqual(started.count(self.CHECK), 2)
        self.assertRegex(self.state(identifier)["why"], r"\. origin/main at \w{12} passes check without this entry\.$")

    def test_a_failure_origin_main_has_too_is_named_in_the_entrys(self):
        """vocaro/queuekeeper#180: main took a finding past the queue, so a clean entry fails the preflight lane on top
        of it, and can never pass alone. Its failure says that origin/main fails the lane too, with the same finding,
        so that its session looks for main's fix instead of adding it again."""
        run(self.repo, "git", "checkout", "-q", "main")
        run(self.repo, "git", "pull", "-q", "--ff-only", "origin", "main")
        (self.repo / "old").write_text(FLAGGED)
        run(self.repo, "git", "add", "old")
        run(self.repo, "git", "commit", "-qm", "Past the queue")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("other", "other", content="a clean point\n")
        [identifier] = self.add("other", checked=False)
        said = self.rounds()
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed")
        self.assertEqual(self.gates(), 0)
        self.assertRegex(entry["why"], r"is unknown\. origin/main at \w{12} fails check too, without this entry, "
                                       r"with the same 1 finding: main may need a fix first")
        main_log = entry["why"].rsplit("; see ", 1)[1].rstrip(".")
        self.assertTrue(main_log.endswith("-check-origin-main.log"), main_log)
        self.assertIn("old:1:", Path(main_log).read_text())
        self.assertTrue(any(words.startswith("check exited 1 on origin/main at") for words in said), said)

    def unlaunched(self):
        """Take the launcher out of main, as a project that followed getting started has none, and return how the
        queue's toolkit is run in its place (vocaro/queuekeeper#108)."""
        run(self.repo, "git", "rm", "-q", "scripts/qk")
        run(self.repo, "git", "commit", "-qm", "Drop the launcher")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        return [sys.executable, str(Path(os.environ["QUEUEKEEPER_ROOT"]).resolve() / "bin/qk")]

    def test_a_project_with_no_launcher_runs_its_gate_with_the_queues_toolkit(self):
        qk = self.unlaunched()
        self.commit("fix", "fix", content="a clean point\n")
        [identifier] = self.add("fix")
        with self.lanes_run() as started: said = self.rounds()
        self.assertEqual(self.state(identifier)["state"], "landed")
        # The preflight lane runs unadmitted as its own command, and the gate still goes through qk run, admitted and
        # placed, by the toolkit's own qk.
        self.assertEqual(started[0], self.CHECK)
        self.assertEqual((started[1][:2], started[1][2], started[1][-2:]), (qk, "--project", ["run", "gate"]))
        self.assertIn("check exited 0 in the queue's checkout, unadmitted, as a check that takes seconds", said)

    def test_with_no_launcher_a_docs_only_batch_runs_its_checks(self):
        self.unlaunched()
        self.commit("doc/guide.md", "guide", "# Guide\n")
        [identifier] = self.add("guide")
        said = self.rounds()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.state(identifier)["docsOnly"], ["check", "docs"])
        for lane in ("check", "docs"):
            self.assertIn(f"{lane} exited 0 in the queue's checkout, unadmitted, as a check that takes seconds", said)

    def test_a_bare_qk_docs_lane_with_no_launcher_runs_unadmitted_by_the_queues_toolkit(self):
        # vocaro/queuekeeper#340: the docs lane written with the bare qk is the toolkit's check, as quick reads it, and
        # runs by the queue's toolkit: the installed qk, which refuses, never runs.
        self.unlaunched()
        config = self.config()
        config["lanes"]["docs"] = {"command": ["qk", "docs", "check"]}
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "commit", "-qam", "Name the docs lane by the bare qk")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        installed_qk_refuses(self)
        self.commit("doc/guide.md", "guide", "# Guide\n")
        [identifier] = self.add("guide")
        said = self.rounds()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIn("docs exited 0 in the queue's checkout, unadmitted, as a check that takes seconds", said)


class LaneUnmovedBound(Fixture):
    """vocaro/queuekeeper#70: qk run names a lane's unmovedMinutes, in seconds, to the admission it and what its command
    starts take, and a lane that declares none names none, not even an outer lane's."""

    def test_qk_run_names_the_bound_its_lane_declares_and_no_other(self):
        seen = self.base / "seen"
        config = self.config()
        config["lanes"]["gate"] = {"command": ["python3", "-c", "import os, sys; open(sys.argv[1], 'w').write("
                                               f"os.environ.get({mq.resources.UNMOVED_VARIABLE!r}, 'none'))", str(seen)],
                                   "unmovedMinutes": 90}
        self.publish(config, "Declare the gate's unmoved bound")
        def run():
            with patch.object(cli, "refresh_policy", return_value="policy"), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as said:
                self.assertEqual(cli.main(["--project", str(self.repo), "run", "--here", "gate"]), 0, said.getvalue())
            return seen.read_text()
        self.assertEqual(run(), "5400")
        self.assertNotIn(mq.resources.UNMOVED_VARIABLE, os.environ)
        del config["lanes"]["gate"]["unmovedMinutes"]
        self.publish(config, "Declare none")
        with patch.dict(os.environ, {mq.resources.UNMOVED_VARIABLE: "60"}):
            self.assertEqual(run(), "none")
            self.assertEqual(os.environ[mq.resources.UNMOVED_VARIABLE], "60")


class LaneThatCannotStart(Fixture):
    """A lane whose command cannot start is reported as that, not as the commit failing: qk run exits NOT_STARTED
    with a not-started receipt, and the queue holds for a session with every entry waiting (vocaro/queuekeeper#108)."""

    def eng_run(self, *words):
        with patch.object(cli, "refresh_policy", return_value="policy"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as said:
            status = cli.main(["--project", str(self.repo), "run", "--here", *words])
        return status, said.getvalue()

    def lane(self, command):
        config = self.config()
        config["lanes"]["gate"] = {"command": command}
        self.publish(config, "Change the gate")

    def receipt(self):
        return json.loads((self.repo / ".build/queuekeeper/gate/source.json").read_text())

    def test_an_interpreter_with_no_file_to_run_could_not_start(self):
        # python3 exits 2 with "can't open file", as a failure would; qk run reads the file system instead.
        self.lane(["python3", "scripts/missing.py"])
        status, said = self.eng_run("gate")
        self.assertEqual(status, mq.lane_results.NOT_STARTED)
        self.assertEqual(self.receipt()["outcome"], "not-started")
        self.assertIn("python3 has no scripts/missing.py to run in ", self.receipt()["notStarted"])
        self.assertIn("qk run gate: could not start (exit 127), on this Mac", said)
        self.assertTrue((self.repo / ".build/queuekeeper/gate/run.log").read_text().startswith(
            "queuekeeper: gate could not start: "))

    def test_a_command_the_system_cannot_start_could_not_start(self):
        self.lane(["./no-such-tool"])
        status, _said = self.eng_run("gate")
        self.assertEqual(status, mq.lane_results.NOT_STARTED)
        self.assertEqual(self.receipt()["outcome"], "not-started")
        self.assertIn("Command did not start", self.receipt()["notStarted"])

    def test_a_command_that_starts_and_exits_127_or_2_is_a_failure(self):
        # Negative control: what the command itself exits is its own, whatever the status.
        for exit_status in (127, 2):
            with self.subTest(exit_status=exit_status):
                self.lane(["python3", "-c", f"import sys; sys.exit({exit_status})"])
                status, said = self.eng_run("gate")
                self.assertEqual(status, exit_status)
                self.assertEqual(self.receipt()["outcome"], "failed")
                self.assertNotIn("notStarted", self.receipt())
                self.assertNotIn("could not start", said)

    def test_the_queue_holds_and_blames_no_commit(self):
        self.lane(["python3", "scripts/missing.py"])
        self.commit("fix", "fix", content="a labeled point\n")
        [identifier] = self.add("fix")
        with patch("builtins.print"): self.work()
        self.assertEqual(self.state(identifier)["state"], "queued")
        held = mq.Queue(self.repo).held()
        self.assertIn("for a session, not the owner: gate could not start on this Mac (", held)
        self.assertIn("python3 has no scripts/missing.py to run in ", held)
        self.assertIn("says nothing of the batch's commits and none is sent back", held)
        self.assertNotIn("fail on this commit", held)

    def test_a_lane_whose_own_command_exits_127_still_sends_the_commit_back(self):
        # Negative control: a command that started and exited 127 leaves no not-started receipt.
        self.lane(["python3", "-c", "import sys; sys.exit(127)"])
        self.commit("fix", "fix", content="a labeled point\n")
        [identifier] = self.add("fix")
        with patch("builtins.print"): self.work()
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertIn("the queue's lanes fail on this commit", self.state(identifier)["why"])
        self.assertIsNone(mq.Queue(self.repo).held())


class LanePolicy(Fixture):
    """A lane in the fixture reads the policy from a local origin: no GitHub, and no write to the real checkout (#298)."""
    def traced(self, *words, **variables):
        """What Git says it ran for words, a command in the fixture's project, with variables in its environment."""
        trace = self.base / "command.trace"
        environment = {key: value for key, value in {**os.environ, **variables}.items() if value is not None}
        subprocess.run(words, cwd=self.repo, capture_output=True, stdin=subprocess.DEVNULL, timeout=stretched(60),
                       env={**environment, "GIT_TRACE": str(trace), "GIT_TERMINAL_PROMPT": "0"})
        return trace.read_text()

    def test_the_trace_shows_a_fetch_over_https_and_the_fixture_refuses_one(self):
        """The negative controls, at a port on this Mac that nothing answers, so that neither needs the network: what
        the lane's test looks for is what Git prints for HTTPS, and the fixture's own Git never gets that far."""
        fetch = ("git", "ls-remote", "https://127.0.0.1:1/toolkit.git")
        self.assertIn("remote-http", self.traced(*fetch, GIT_ALLOW_PROTOCOL=None))
        (self.base / "command.trace").unlink()
        self.assertNotIn("remote-http", self.traced(*fetch))

    def test_the_lanes_toolkit_is_a_clean_copy_whose_origin_is_local(self):
        kit, origin = local_toolkit()
        self.assertEqual(os.environ["QUEUEKEEPER_ROOT"], str(kit))
        self.assertNotEqual(kit.resolve(), ROOT.resolve())
        self.assertEqual(run(kit, "git", "remote", "get-url", "origin"), str(origin))
        self.assertEqual(run(kit, "git", "rev-parse", "origin/main"), run(kit, "git", "rev-parse", "HEAD"))
        self.assertEqual(cli.source_identity(kit)["workingChangesSHA256"], mq.remote.CLEAN)


if __name__ == "__main__":
    unittest.main()

"""RemoteResultTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). What comes back from a
run: receipts, counts, results, logs and kept evidence."""
import contextlib
import importlib.util
from io import StringIO
import json
import os
import plistlib
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import lane_report, lane_results, offload_host, remote, resources
from queuekeeper_mobile import devices
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support.remote_farm import RemoteCase, commit_all, git, without_toolkit

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


class RemoteResultTests(RemoteCase):
    """What comes back from a run: receipts, counts, results, logs and kept evidence."""

    def scroll_bars_recording(self, name, setting, *devices):
        """A recording of defaults and ioreg (offload_host.SCROLL_BARS_RECORDING) for one Mac, its path."""
        path = self.project.parent / f"scroll-bars-{name}.json"
        listed = [{"Product": device, "PrimaryUsagePage": 1, "PrimaryUsage": 2} for device in devices]
        path.write_text(json.dumps({"defaults": [0, f"{setting}\n", ""],
                                    "ioreg": [0, plistlib.dumps(listed).decode(), ""]}))
        return str(path)

    def test_a_lanes_record_says_which_scroll_bar_kind_the_mac_that_ran_it_gives(self):
        """historical issue 229: a dispatched lane's record and log carry another Mac's reading, with this Mac's
        beside it as the sender's, and a lane run here carries this Mac's, each said once in the log."""
        here, there = self.scroll_bars_recording("here", "Automatic"), self.scroll_bars_recording("there", "Automatic", "USB Mouse")
        with patch.dict(os.environ, {offload_host.SCROLL_BARS_RECORDING: here, "FAKE_SCROLL_BARS": there}):
            status, output, error = self.run_here("check")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertEqual((receipt["result"]["host"]["scrollBars"]["kind"], receipt["result"]["host"]["scrollBars"]["pointingDevices"]),
                         ("legacy", ["USB Mouse"]))
        self.assertEqual(receipt["local"]["scrollBars"]["kind"], "overlay")
        self.assertEqual(receipt["result"]["receipt"]["scrollBars"]["kind"], "legacy")
        self.assertEqual(receipt["result"]["receipt"]["displays"]["online"][0]["scale"], 1)
        self.assertIn("queuekeeper: displays: Test display (main)", output + error)
        self.assertEqual((output + error).count("queuekeeper: displays: "), 1, output + error)
        # check has a provision lane, which runs first on another Mac and says nothing of its own.
        self.assertRegex(output + error, r"queuekeeper: scroll bars: legacy \(AppleShowScrollBars Automatic, pointing devices: USB Mouse\) "
                                         r"on \S+ at ")
        self.assertEqual((output + error).count("queuekeeper: scroll bars: "), 1, output + error)
        # Run here, the record and the line are this Mac's.
        with patch.dict(os.environ, {offload_host.SCROLL_BARS_RECORDING: here, "FAKE_SCROLL_BARS": there}):
            status, output, error = self.run_here("--here", "gate")
        self.assertEqual(status, 0, output + error)
        receipt = self.ran_here()
        self.assertEqual((receipt["ranOn"], receipt["scrollBars"]["kind"]), ("this Mac", "overlay"))
        self.assertRegex(error, r"queuekeeper: scroll bars: overlay \(AppleShowScrollBars Automatic, no pointing device but a built-in "
                                r"one\) on this Mac \(\S+\) at ")
        self.assertEqual(error.count("queuekeeper: scroll bars: "), 1, error)
        self.assertEqual(receipt["displays"]["online"][0]["scale"], 1)
        self.assertEqual(error.count("queuekeeper: displays: "), 1, error)

    def test_a_reading_that_cannot_be_taken_says_so_in_the_record_and_the_log(self):
        """historical issue 229: the lane still runs, and nothing unread is recorded as a value."""
        missing = str(self.project.parent / "no-scroll-bars-recording.json")
        with patch.dict(os.environ, {offload_host.SCROLL_BARS_RECORDING: missing}):
            status, output, error = self.run_here("--here", "gate")
        self.assertEqual(status, 0, output + error)
        read = self.ran_here()["scrollBars"]
        self.assertEqual((read["kind"], read["setting"], read["pointingDevices"]), ("unknown", None, None))
        self.assertIn("queuekeeper: scroll bars: unknown (AppleShowScrollBars could not be read: the recording", error)

    def test_a_whole_lane_on_another_mac_is_held_here_to_its_last_pass_on_main(self):
        """The Mac that ran the lane holds none of this repository's kept runs, so the Mac that sent it judges its count
        against them, and keeps and returns a fall as a failure (count_history)."""
        git(self.project, "update-ref", "refs/heads/main", "HEAD")
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        kept = remote.store(self.project) / self.commit / "gate.json"
        receipt = json.loads(kept.read_text())
        self.assertEqual(receipt["ranOn"], "fake")
        self.assertEqual(receipt["result"]["receipt"]["tests"], {"executed": 2, "skipped": 0})
        # As if the pass on main had run a test more than the lane now runs.
        receipt["result"]["receipt"]["tests"]["executed"] = 3
        kept.write_text(json.dumps(receipt))
        (self.project / "notes.txt").write_text("a change\n")
        fell = commit_all(self.project)
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 2, output + error)
        self.assertIn(f"gate executed 2 tests, 1 fewer than the 3 its last passing whole run on "
                      f"{receipt['result']['receipt']['mac']} executed at {self.commit[:12]}", error)
        failed = json.loads((remote.store(self.project) / fell / "gate.json").read_text())
        self.assertEqual((failed["result"]["exitStatus"], failed["result"]["receipt"]["outcome"]), (2, "failed"))
        self.assertIn("Tests-Removed: gate", failed["result"]["receipt"]["error"])
        self.assertIsNone(remote.passed(self.project, "gate"))
        # The negative control: a commit that says the lane's tests were removed lands the fall.
        git(self.project, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "--allow-empty",
            "-m", "Remove a test\n\nTests-Removed: gate")
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("which a commit since says with Tests-Removed: gate", error)

    def test_a_standalone_lane_inside_a_remote_gate_is_kept_and_held_to_its_count(self):
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["ios"] = {"command": [sys.executable, "-c",
            "from pathlib import Path; print(f'Ran {Path(\"selected\").read_text()} tests\\n\\nOK')"]}
        settings["lanes"]["outer"] = {"command": ["sh", "-c",
            '"$0" "$QUEUEKEEPER_ROOT/bin/qk" --project . run --here ios', sys.executable]}
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        (self.project / "selected").write_text("5")
        baseline = commit_all(self.project)
        git(self.project, "update-ref", "refs/heads/main", baseline)

        status, output, error = self.qk("remote", "run", "outer")
        self.assertEqual(status, 0, output + error)
        kept = remote.store(self.project) / baseline / "ios.json"
        receipt = json.loads(kept.read_text())
        self.assertEqual(receipt["outerLane"], "outer")
        self.assertEqual(receipt["result"]["receipt"]["tests"], {"executed": 5, "skipped": 0})

        (self.project / "selected").write_text("4")
        candidate = commit_all(self.project)
        status, output, error = self.qk("remote", "run", "outer")
        self.assertEqual(status, 2, output + error)
        self.assertIn("ios executed 4 tests, 1 fewer than the 5", error)
        self.assertIn("Tests-Removed: ios", error)
        self.assertFalse((remote.store(self.project) / candidate / "ios.json").exists())

        git(self.project, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q",
            "--allow-empty", "-m", "Remove an iOS test\n\nTests-Removed: ios")
        status, output, error = self.qk("remote", "run", "outer")
        self.assertEqual(status, 0, output + error)
        self.assertIn("which a commit since says with Tests-Removed: ios", error)

    def test_dispatched_groups_hold_their_members_to_history_even_inside_a_gate(self):
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        for name in ("ios", "mac"):
            settings["lanes"][name] = {"command": [sys.executable, "-c",
                f"from pathlib import Path; count = int(Path({name!r}).read_text()); "
                + ("print(f\"test_skip_{count} (fixture.Tests.test_skip_{count}) ... skipped 'fixture skip'\"); "
                   if name == "ios" else "") +
                "print(f'Ran {count + 1} tests\\n\\nOK (skipped=1)')"]}
        settings["lanes"]["suites"] = {"parallel": ["ios", "mac"]}
        settings["lanes"]["outer"] = {"command": ["sh", "-c",
            '"$0" "$QUEUEKEEPER_ROOT/bin/qk" --project . run --here suites', sys.executable]}
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        def landed(ios, mac):
            (self.project / "ios").write_text(str(ios))
            (self.project / "mac").write_text(str(mac))
            commit = commit_all(self.project)
            git(self.project, "update-ref", "refs/heads/main", commit)
            return commit
        first = landed(5, 3)
        status, output, error = self.qk("remote", "run", "outer")
        self.assertEqual(status, 0, output + error)
        store = remote.store(self.project) / first
        kept = json.loads((store / "suites.json").read_text())
        self.assertEqual(kept["result"]["receipt"]["lanes"]["ios"]["executedTests"], 5)
        artifact = kept["result"]["receipt"]["skipEvidence"]
        manifest = store / kept["keptResults"] / artifact
        evidence = json.loads(manifest.read_text())
        self.assertEqual(evidence["members"]["ios"], {
            "reported": 1, "coverage": "matches-count", "truncated": False,
            "skips": [{"runner": "unittest", "test": "fixture.Tests.test_skip_5", "reason": "fixture skip"}]})
        self.assertEqual(evidence["members"]["mac"], {
            "reported": 1, "coverage": "aggregate-only", "truncated": False, "skips": []})
        self.assertNotIn("fixture.Tests.test_skip_5", json.dumps(kept))
        remote_log = self.checkout(0) / ".build/queuekeeper/suites/lanes/ios.log"
        self.assertIn("fixture.Tests.test_skip_5", remote_log.read_text())
        landed(4, 4)
        for command in (("suites",), ("--serial", "suites"), ("outer",)):
            with self.subTest(command=command):
                status, output, error = self.qk("remote", "run", *command)
                self.assertEqual(status, 1, output + error)
                self.assertIn("suites: ios executed 4 tests, 1 fewer than the 5", error)
                self.assertIn("Tests-Removed: ios", error)
        member = self.lane_files("suites", "ios")[1]
        self.assertEqual((member["outcome"], member["executedTests"]), ("failed", 4))
        self.assertIn("fixture.Tests.test_skip_4", remote_log.read_text())
        self.assertEqual(json.loads(manifest.read_text()), evidence)

    def test_a_reviewed_correction_changes_only_the_nested_groups_execution_floor(self):
        skips = Path(self.temp.name) / "skips"
        skips.write_text("0")
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"].update({
            "unit": {"command": [sys.executable, "-c",
                      f"from pathlib import Path; print('Executed 5 tests, with', Path({str(skips)!r}).read_text(), "
                      "'tests skipped')"]},
            "suites": {"parallel": ["unit"]},
            "gate": {"command": ["sh", "-c", '"$0" "$QUEUEKEEPER_ROOT/bin/qk" --project . run --here suites',
                                 sys.executable]},
        })
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        first = commit_all(self.project)
        git(self.project, "update-ref", "refs/remotes/origin/main", first)
        status, output, error = self.qk("remote", "run", "gate")
        self.assertEqual(status, 0, output + error)
        store = remote.store(self.project)
        historical = store / first / "suites.json"
        original = historical.read_bytes()
        mac = json.loads(original)["mac"]
        skips.write_text("1")
        status, output, error = self.qk("remote", "run", "unit")
        self.assertEqual(status, 0, output + error)
        git(self.project, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "--allow-empty",
            "-m", "Candidate")
        status, output, error = self.qk("remote", "run", "gate")
        self.assertEqual(status, 1, output + error)
        self.assertIn("unit executed 4 tests, 1 fewer than the 5", error)
        command = ("test-count", "correct", "suites", "unit", "--baseline", first, "--mac", mac,
                   "--reason", "Reviewed whole member control")
        status, output, error = self.qk(*command, "--dry-run")
        self.assertEqual(status, 0, output + error)
        self.assertIn("Would record correction", output)
        self.assertFalse((store / "count-corrections").exists())
        status, output, error = self.qk(*command)
        self.assertEqual(status, 0, output + error)
        status, output, error = self.qk("remote", "run", "gate")
        self.assertEqual(status, 0, output + error)
        skips.write_text("2")
        status, output, error = self.qk("remote", "run", "gate")
        self.assertEqual(status, 1, output + error)
        self.assertIn("unit executed 3 tests, 1 fewer than the 4", error)
        self.assertIn("as corrected in", error)
        self.assertEqual(historical.read_bytes(), original)

    def test_a_receipt_from_before_the_rename_counts_as_one_of_now(self):
        # Receipts written before historical issue 58 say another Mac's run ran on the build host.
        self.assertEqual(self.run_here("gate")[0], 0)
        kept = remote.store(self.project) / self.commit / "gate.json"
        receipt = json.loads(kept.read_text())
        self.assertEqual((receipt["ranOn"], receipt["result"]["receipt"]["ranOn"]), ("fake", offload_host.mac_name()))
        for name in ["build host", "second Mac"]:
            with self.subTest(name):
                receipt["ranOn"] = receipt["result"]["receipt"]["ranOn"] = name
                kept.write_text(json.dumps(receipt))
                self.assertEqual(remote.passed(self.project, "gate")["ranOn"], name)
                status, output, _error = self.qk("remote", "passed", "gate")
                self.assertEqual(status, 0)
                self.assertIn(f"gate passed at {self.commit}", output)
        # The negative control: a receipt of a run that failed counts for nothing.
        receipt["result"]["exitStatus"] = 1
        kept.write_text(json.dumps(receipt))
        self.assertIsNone(remote.passed(self.project, "gate"))

    def test_serial_runs_a_group_here_as_the_serial_reference(self):
        status, output, error = self.run_here("--serial", "pair")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/pair/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["hereBecause"], receipt["jobs"]),
                         ("this Mac", "--serial runs the serial reference here", 1))
        self.assertFalse((self.project / ".build/queuekeeper/remote/pair").exists())
        self.assertFalse((self.home / remote.ROOT).exists())
        # The negative control: without --serial the group goes to another Mac.
        self.assertEqual(self.run_here("pair")[0], 0)
        self.assertTrue((self.project / ".build/queuekeeper/remote/pair/source.json").exists())

    def lane_files(self, group, lane, place=None):
        """A lane's log and receipt among its group's results: here, or in the directory place names."""
        lanes = (place or self.project / ".build/queuekeeper/remote" / group) / "lanes"
        return (lanes / f"{lane}.log").read_text(), json.loads((lanes / f"{lane}.json").read_text())

    def test_what_a_lane_writes_in_its_results_comes_back_from_the_farm_mac(self):
        results = self.project / ".build/queuekeeper/remote/transcripts"
        with patch.object(remote.plugins, "report_results") as reported:
            status, output, error = self.qk("remote", "run", "transcripts")
        self.assertEqual(status, 0, output + error)
        # A plugin reports this dispatch's own results, not the latest, which a run beside it may have replaced
        # (vocaro/queuekeeper#9).
        [(reading,)] = [call.args for call in reported.call_args_list]
        self.assertEqual(reading.parent.parent.parent.resolve(), (results.parent / remote.DISPATCHES).resolve())
        self.assertEqual((reading / "session-1/transcript.txt").read_text(), "VO: Next Page")
        self.assertEqual((results / "results/session-1/transcript.txt").read_text(), "VO: Next Page")
        self.assertEqual(json.loads((results / "source.json").read_text())["returned"],
                         ["results/session-1/transcript.txt"])
        self.assertIn(f"remote: 1 file the run wrote in its results/ came back in {results.resolve()}/results", error)
        # A later run that writes nothing there sends back nothing an earlier run left.
        status, output, error = self.qk("remote", "run", "transcripts", "--", "skip")
        self.assertEqual(status, 0, output + error)
        self.assertFalse((results / "results").exists())
        self.assertNotIn("returned", json.loads((results / "source.json").read_text()))
        # Only a file under a returned directory, by a path that stays in it, or one named exactly.
        for path, wanted in [("results/a.txt", True), ("results/x/b.txt", True), ("lanes/x.log", True),
                             ("results/", False), ("results/../run.log", False), ("/results/a", False),
                             ("other/a.txt", False), ("lanes/y.log", False), (None, False)]:
            with self.subTest(path):
                self.assertEqual(remote.returned_path(path, ["lanes/x.log", "results/"]), wanted)

    def test_eng_run_gives_a_lane_its_results_directory_here_and_a_groups_lanes_each_one_of_their_own(self):
        engineering = (self.project / ".build/queuekeeper").resolve()
        status, output, error = self.run_here("--here", "noted")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"results in {engineering}/noted/results\n", (engineering / "noted/run.log").read_text())
        self.assertEqual((engineering / "noted/results/note.txt").read_text(), "noted")
        status, output, error = self.run_here("--serial", "notes")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"results in {engineering}/notes/results/noted\n",
                      (engineering / "notes/lanes/noted.log").read_text())
        self.assertEqual((engineering / "notes/results/noted/note.txt").read_text(), "noted")
        # Each lane's own: one that writes nothing has an empty one.
        self.assertEqual(list((engineering / "notes/results/left").iterdir()), [])

    def test_a_group_on_the_farm_mac_brings_back_what_its_lanes_wrote_in_their_results(self):
        # Wait for an actual observation, rather than assuming a very short command was sampled.
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        observe = ("import os, pathlib, time\n"
                   "path = pathlib.Path(os.environ['QUEUEKEEPER_RESULTS_DIR']).parents[1] / 'lanes/left.progress.json'\n"
                   f"deadline = time.monotonic() + {stretched(30)!r}\n"
                   "while not path.exists():\n"
                   "    if time.monotonic() > deadline: raise SystemExit('no progress observation')\n"
                   "    time.sleep(.01)\nprint('Ran 2 tests')\n")
        settings["lanes"]["left"]["command"] = [sys.executable, "-c", observe]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        results = self.project / ".build/queuekeeper/remote/notes"
        status, output, error = self.qk("run", "notes")
        self.assertEqual(status, 0, output + error)
        self.assertEqual((results / "results/noted/note.txt").read_text(), "noted")
        self.assertIn("results/noted/note.txt", json.loads((results / "source.json").read_text())["returned"])
        self.assertIn(f"in {results.resolve()}/results, from noted", error)
        observation = json.loads((results / "source.json").read_text())["result"]["receipt"]["lanes"]["left"]["stall"]
        self.assertEqual((observation["state"], observation["action"]), ("exit-0", "report"))
        there = (self.checkout(0) / ".build/queuekeeper").resolve()
        self.assertIn(f"results in {there}/notes/results/noted\n", self.lane_files("notes", "noted")[0])
        # A lane alone there writes in its own results/, which comes back as the lane's.
        status, output, error = self.qk("run", "kept-tests")
        self.assertEqual(status, 0, output + error)
        self.assertEqual((output + error).count("iPhone: passed 0.500s T/a()\n"), 1, output + error)
        self.assertEqual((output + error).count("iPhone: T/a(): Files Recents loaded after 0 s\n"), 1, output + error)
        record = self.project / ".build/queuekeeper/remote/kept-tests/results/simulator-tests/iPhone.json"
        self.assertEqual(json.loads(record.read_text())["tests"][0]["activities"],
                         [{"title": "Files Recents loaded after 0 s", "seconds": 0}])
        status, output, error = self.qk("run", "noted")
        self.assertEqual(status, 0, output + error)
        self.assertEqual((self.project / ".build/queuekeeper/remote/noted/results/note.txt").read_text(), "noted")
        self.assertNotIn(", from ", error)

    def test_an_android_lane_reports_its_returned_emulator_test_results(self):
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["plugins"].append("queuekeeper_android")
        record = {"run": "pixel_8", "keptBy": "qk android emulator-tests", "status": 0, "seconds": 3,
                  "crashed": None, "tests": [
                      {"test": "example.Tests#open", "outcome": "failed", "seconds": 0.5, "reason": "AssertionError"},
                      {"test": "example.Tests#close", "outcome": "skipped", "seconds": None}]}
        command = ("import os, pathlib; folder = pathlib.Path(os.environ['QUEUEKEEPER_RESULTS_DIR']) / 'emulator-tests'; "
                   "folder.mkdir(); "
                   f"(folder / 'pixel_8.json').write_text({json.dumps(record)!r}); "
                   "print('FAIL pixel_8: Executed 2 tests, with 1 tests skipped'); "
                   "print('    FAILED example.Tests#open'); raise SystemExit(1)")
        settings["lanes"]["instrumented"] = {"command": [sys.executable, "-c", command], "resource": "heavy"}
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)

        status, output, error = self.qk("run", "instrumented")
        self.assertEqual(status, 1, output + error)
        self.assertEqual(output.count("pixel_8: failed 0.500s example.Tests#open (AssertionError)"), 1, output + error)
        self.assertEqual(output.count("pixel_8: skipped no time example.Tests#close"), 1, output + error)
        self.assertEqual(output.count("pixel_8: 0 passed, 1 failed, 1 skipped, 0 unmeasured (adb exit status 0)"),
                         1, output + error)
        results = self.project / ".build/queuekeeper/remote/instrumented"
        self.assertEqual(json.loads((results / "results/emulator-tests/pixel_8.json").read_text()), record)
        receipt = json.loads((results / "source.json").read_text())
        self.assertEqual(receipt["returned"], ["results/emulator-tests/pixel_8.json"])
        self.assertEqual(receipt["result"]["exitStatus"], 1)

    def test_a_lane_nested_in_a_dispatched_lane_brings_its_results_back_and_they_are_kept_by_commit(self):
        # The gate at a commit keeps its suites' per-test results, which the slot's next run would overwrite (#218).
        results = self.project / ".build/queuekeeper/remote/nesting"
        status, output, error = self.qk("run", "nesting")
        self.assertEqual(status, 0, (results / "run.log").read_text(errors="replace") if (results / "run.log").exists()
                         else output + error)
        self.assertEqual((results / "results/noted/note.txt").read_text(), "noted")
        kept = remote.store(self.project) / self.commit
        receipt = json.loads((kept / "nesting.json").read_text())
        self.assertEqual(receipt["keptResults"], "nesting.results")
        self.assertEqual((kept / "nesting.results/noted/note.txt").read_text(), "noted")
        status, output, _ = self.qk("remote", "passed", "nesting")
        self.assertEqual(status, 0, output)
        self.assertIn(f"Its results are kept in {kept / 'nesting.results'}", output)
        # The nested lane's own results stay where they were, in the slot's checkout.
        self.assertEqual((self.checkout(0) / ".build/queuekeeper/noted/results/note.txt").read_text(), "noted")
        # The negative control: a lane that writes nothing in results/ keeps none of its own.
        status, output, error = self.qk("run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("keptResults", json.loads((kept / "check.json").read_text()))
        self.assertFalse((kept / "check.results").exists())

    def test_a_run_sent_to_the_farm_mac_ends_with_one_summary_from_what_came_back(self):
        status, output, error = self.qk("run", "check")
        self.assertEqual(status, 0, output + error)
        lines = error.splitlines()
        receipt = json.loads(Path(lines[-1].removeprefix("  receipt: ")).read_text())
        self.assertEqual(lines[-5:-3], ["qk run check: passed, on fake", "  tests: 2 passed, 0 failed, 0 skipped, 0 unmeasured"])
        self.assertEqual(receipt["lane"], "check")
        # The load of the Mac that ran it, which its own run read and kept in the receipt that came back, beside the
        # verdict (vocaro/queuekeeper#133).
        there = receipt["result"]["receipt"]
        self.assertEqual(there["ranOn"], offload_host.mac_name())
        self.assertGreaterEqual(len(there["load"]["readings"]), 1)
        self.assertEqual(lines[-2], f"  Queuekeeper: {there['toolkit']['revision']}")
        self.assertEqual(lines[-3], lane_report.load_line(there, "passed"))
        self.assertRegex(lines[-3], r"^  load: the one-minute load (was highest [\d.]+, last [\d.]+ over \d+ readings?"
                                    r"|could not be read), and the CPU ")
        # Another Mac's own run prints none, which would repeat it with that Mac's paths.
        self.assertEqual((output + error).count("qk run check:"), 1, output + error)
        # A lane that returned the unmeasured status there is not passed here, and says that Mac's load as well.
        status, output, error = self.qk("run", "fail")
        self.assertEqual(status, 3, output + error)
        lines = error.splitlines()
        self.assertEqual(lines[-5], "qk run fail: unmeasured (exit 3), on fake")
        there = json.loads(Path(lines[-1].removeprefix("  receipt: ")).read_text())["result"]["receipt"]
        self.assertEqual(lines[-2], f"  Queuekeeper: {there['toolkit']['revision']}")
        self.assertEqual(lines[-3], lane_report.load_line(there, "unmeasured"))
        self.assertIn("load", there)

    def test_a_lane_group_sent_with_remote_run_ends_with_the_load_of_the_mac_it_ran_on_passed_or_not(self):
        # On 2026-11-13 a gate measured with `qk remote run gate` passed, and nothing it printed or kept gave the
        # load of the Mac it ran on (vocaro/queuekeeper#133).
        status, output, error = self.qk("remote", "run", "pair")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/pair/source.json").read_text())
        there = receipt["result"]["receipt"]
        self.assertEqual(there["parallel"], ["left", "right"])
        self.assertGreaterEqual(len(there["load"]["readings"]), 1)
        said = [line for line in error.splitlines() if line.startswith("remote: load on ")]
        self.assertEqual(said, [f"remote: load on {remote.called('fake')} while pair ran: "
                                f"{lane_report.load_said(there, True)}"], error)
        self.assertRegex(said[0], r"while pair ran: the one-minute load (was highest [\d.]+, last [\d.]+ over \d+ "
                                  r"readings?|could not be read), and the CPU ")
        # A lane that did not pass says it too.
        status, output, error = self.qk("remote", "run", "fail")
        self.assertEqual(status, 3, output + error)
        there = json.loads((self.project / ".build/queuekeeper/remote/fail/source.json").read_text())["result"]["receipt"]
        self.assertIn(f"remote: load on {remote.called('fake')} while fail ran: {lane_report.load_said(there, False)}",
                      error.splitlines())
        # The negative control: `qk run` sent there says it once, in its own summary, and not on a line of its own.
        status, output, error = self.qk("run", "pair")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("remote: load on ", error)
        self.assertEqual(sum(line.startswith("  load: ") for line in error.splitlines()), 1, error)

    @without_toolkit
    def test_keep_keeps_a_runs_results_beside_its_receipt_and_an_earlier_runs_as_an_attempt(self):
        base = Path(self.temp.name) / "keeping"
        kept, results = base / "store/COMMIT", base / "results"
        (results / "suites/ios-tests").mkdir(parents=True)
        (results / "suites/ios-tests/shard.log").write_text("✔ Test \"t\" passed after 0.7 seconds.\n")
        remote.keep(kept, "gate", {"lane": "gate", "run": 1}, results)
        self.assertEqual(json.loads((kept / "gate.json").read_text())["keptResults"], "gate.results")
        self.assertIn("passed after 0.7", (kept / "gate.results/suites/ios-tests/shard.log").read_text())
        self.assertFalse((kept / "gate.attempts").exists())
        # A later run's results replace them beside the receipt, and the earlier run's, with its receipt, become
        # attempt 1 rather than going (#2).
        shutil.rmtree(results)
        (results / "other").mkdir(parents=True)
        (results / "other/note.txt").write_text("later")
        remote.keep(kept, "gate", {"lane": "gate", "run": 2}, results)
        self.assertEqual(sorted(str(p.relative_to(kept)) for p in kept.rglob("*") if p.is_file()),
                         ["gate.attempts/1/receipt.json", "gate.attempts/1/results/suites/ios-tests/shard.log",
                          "gate.json", "gate.results/other/note.txt"])
        self.assertEqual(json.loads((kept / "gate.attempts/1/receipt.json").read_text())["run"], 1)
        self.assertEqual(json.loads((kept / "gate.json").read_text())["run"], 2)
        self.assertEqual([(number, path.relative_to(kept)) for number, path in remote.kept_runs(kept / "gate.results")],
                         [(1, Path("gate.attempts/1/results")), (2, Path("gate.results"))])
        # A run with no results/, or an empty one, keeps none of its own, and the earlier run's stay as an attempt.
        for missing in (None, base / "absent", base / "empty"):
            with self.subTest(missing=missing):
                if missing is not None and missing.name == "empty": missing.mkdir(exist_ok=True)
                # Keeping results moves any still beside the receipt into an attempt too.
                before = len(remote.attempts(kept / "gate.attempts")) + (kept / "gate.results").is_dir()
                remote.keep(kept, "gate", {"lane": "gate"}, results)
                remote.keep(kept, "gate", {"lane": "gate"}, missing)
                self.assertNotIn("keptResults", json.loads((kept / "gate.json").read_text()))
                self.assertFalse((kept / "gate.results").exists())
                self.assertEqual(len(remote.attempts(kept / "gate.attempts")), before + 1)
                self.assertTrue((remote.attempts(kept / "gate.attempts")[-1][1] / "results/other/note.txt").is_file())
        # More than the limit keeps none, and says where they stay.
        with patch.object(remote, "KEPT_RESULTS_LIMIT", 3), \
                contextlib.redirect_stderr(StringIO()) as said:
            remote.keep(kept, "gate", {"lane": "gate"}, results)
        self.assertFalse((kept / "gate.results").exists())
        self.assertIn(f"stay only in {results}", said.getvalue())
        self.assertEqual(sorted(p.name for p in kept.iterdir()), ["gate.attempts", "gate.json"])
        # A commit whose latest run kept nothing is still listed, by its attempts, so they are read and pruned.
        self.assertEqual(remote.all_kept_results(kept.parent), {"gate": [kept / "gate.attempts"]})
        self.assertEqual([number for number, _ in remote.kept_runs(kept / "gate.attempts")], [1, 2, 3, 4, 5])

    @without_toolkit
    def test_keep_keeps_every_attempt_at_a_commit(self):
        base = Path(self.temp.name) / "attempts"
        kept, results = base / "store/COMMIT", base / "results"
        results.mkdir(parents=True)
        (results / "note.txt").write_text("run")
        for run in range(25): remote.keep(kept, "gate", {"lane": "gate", "run": run}, results)
        # No count of reruns removes an earlier one: whether its results may go is results_past_rule's to say.
        self.assertEqual([json.loads((own / "receipt.json").read_text())["run"]
                          for _, own in remote.attempts(kept / "gate.attempts")], list(range(24)))
        self.assertEqual([number for number, _ in remote.kept_runs(kept / "gate.results")], list(range(1, 26)))

    def test_a_group_on_the_farm_mac_brings_each_lanes_log_and_receipt_back(self):
        results = self.project / ".build/queuekeeper/remote/pair"
        for operation in (["run"], ["remote", "run"]):
            with self.subTest(operation):
                shutil.rmtree(results, ignore_errors=True)
                status, output, error = self.qk(*operation, "pair")
                self.assertEqual(status, 0, output + error)
                # It ran there, and each lane's log and receipt came back beside the group's.
                self.assertFalse((self.project / ".build/queuekeeper/pair").exists())
                log, receipt = self.lane_files("pair", "left")
                self.assertIn("Ran 2 tests", log)
                self.assertEqual({key: receipt[key] for key in ("lane", "status", "outcome", "executedTests",
                                                                "skippedTests", "log")},
                                 {"lane": "left", "status": 0, "outcome": "passed", "executedTests": 2,
                                  "skippedTests": 0, "log": "left.log"})
                # A lane's counts read here, from its log and from its receipt.
                log, receipt = self.lane_files("pair", "right")
                self.assertEqual((lane_results.executed_tests(log), lane_results.skipped_tests(log)), (2, 1))
                self.assertEqual((receipt["executedTests"], receipt["skippedTests"], receipt["outcome"]),
                                 (2, 1, "passed"))
                kept = json.loads((results / "source.json").read_text())
                self.assertEqual(kept["returned"], ["lanes/left.log", "lanes/left.json", "lanes/right.log",
                                                    "lanes/right.json",
                                                    "results/" + kept["result"]["receipt"]["skipEvidence"]])
                self.assertEqual(kept["result"]["receipt"]["lanes"]["right"]["executedTests"], 2)
                self.assertIn(f"remote: the logs and receipts of pair's lanes are in "
                              f"{self.project.resolve()}/.build/queuekeeper/remote/pair/lanes: left, right", error)
        # The negative control: without the copy-back, the lanes' files stay in another Mac's checkout.
        there = self.checkout(0) / ".build/queuekeeper/pair"
        shutil.rmtree(results)
        with patch.object(remote, "group_files", return_value=None):
            status, output, error = self.qk("remote", "run", "pair")
        self.assertEqual(status, 0, output + error)
        self.assertTrue((results / "source.json").exists())
        self.assertFalse((results / "lanes").exists())
        self.assertEqual(self.lane_files("pair", "right", there)[1]["executedTests"], 2)
        # A later run that never reaches its lanes sends back nothing an earlier run left there.
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["provision"]["command"] = [sys.executable, "-c", "raise SystemExit(4)"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        commit_all(self.project)
        status, output, error = self.qk("remote", "run", "pair")
        self.assertEqual(status, 2, output + error)
        self.assertIn("could not provision its checkout", error)
        self.assertTrue((results / "run.log").exists())
        self.assertFalse((results / "lanes").exists())
        self.assertFalse((there / "lanes/right.log").exists())

    def test_a_provision_lane_that_no_admission_took_there_is_a_busy_mac_and_one_that_ran_is_not(self):
        """vocaro/queuekeeper#711: `qk remote run` waits in that Mac's queue, first with the provision lane."""
        self.impatient_toolkit()
        with self.busy_mac():
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertRegex(error, r"queuekeeper: not run: fake did not take it: its heavy-work queue cannot take the lane "
                                r"now: Resource queue busy on .+")
        self.assertNotIn(remote.UNPROVISIONED, error)
        # Nothing ran there, so no dispatch says that it did.
        self.assertIsNone(remote.dispatched(self.project, "check", 0))
        # The control: with nothing installed, it passes once that Mac is free.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        # Its command's own 75 is a failure to provision, as any other status is.
        for ends in (4, resources.BUSY):
            with self.subTest(ends=ends):
                self.provision_with(f"raise SystemExit({ends})")
                status, output, error = self.qk("remote", "run", "check")
                self.assertEqual(status, 2, output + error)
                self.assertIn(f"fake could not provision its checkout: the provision lane exited {ends} in ", error)
                self.assertIn("to fix it, give fake what provisioning needs", error)

    def test_a_part_of_a_self_provision_lane_that_no_admission_took_is_a_busy_mac_too(self):
        self.impatient_toolkit()
        self.provision_with("import os, subprocess, sys; os.makedirs('.build', exist_ok=True); "
                            "open('.build/provisioned', 'w').close(); raise SystemExit(subprocess.run([sys.executable, "
                            "os.environ['QUEUEKEEPER_ROOT'] + '/bin/qk', 'admit', '--timeout', '1', '--', 'true']).returncode)",
                            resource="self")
        with self.busy_mac():
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("cannot take the lane now: Resource queue busy on ", error)
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)

    def test_a_stalled_direct_or_group_lane_returns_unmeasured_and_retains_its_observations(self):
        # The real ps sampler has its own independent control. Here deterministic samples isolate
        # remote config forwarding, stopping, admission settlement and copying back typed results.
        sampler = self.toolkit / "src/python/queuekeeper/progress.py"
        with sampler.open("a") as output:
            output.write("\ndef cpu(identities, **_):\n"
                         "    return {pid: (start, 0) for pid, start in identities.items()} "
                         "if identities else None\n")
        commit_all(self.toolkit)
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        # Fixed: one second is the test's configured quiet bound, not a production calibration.
        settings["lanes"].update({
            "quiet": {"command": [sys.executable, "-c", "import time; time.sleep(120)"],
                      "timeout": round(stretched(30)), "stall": {
                          "seconds": 1, "action": "stop", "reason": "fixture's deliberately idle command"}},
            "quiet-group": {"parallel": ["quiet", "left"]}})
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        for lane, observation in (("quiet", "results/progress.json"),
                                  ("quiet-group", "results/quiet/progress.json")):
            status, output, error = self.qk("remote", "run", lane)
            self.assertEqual(status, lane_results.UNMEASURED, output + error)
            directory = self.project / ".build/queuekeeper/remote" / lane
            retained = json.loads((directory / observation).read_text())
            self.assertEqual((retained["phase"], retained["state"]), ("ended", "Stalled"))
            self.assertIsInstance(retained["wait"], str)
            self.assertIn(f"wait {retained['wait']}", output + error)
            self.assertNotEqual(self.qk("remote", "passed", lane)[0], 0)
            if lane == "quiet-group":
                self.assertEqual(self.lane_files(lane, "quiet")[1]["outcome"], "unmeasured")
                self.assertEqual(self.lane_files(lane, "left")[1]["outcome"], "passed")
        # Admission and checkout leases must both be available for a subsequent ordinary run.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)

    def test_a_failed_lane_and_one_its_timeout_ended_bring_their_logs_and_receipts_back(self):
        results = self.project / ".build/queuekeeper/remote/mixed"
        status, output, error = self.qk("run", "mixed")
        self.assertEqual(status, 1, output + error)
        self.assertEqual(json.loads((results / "source.json").read_text())["result"]["exitStatus"], 1)
        log, receipt = self.lane_files("mixed", "broken")
        self.assertIn("Ran 1 tests", log)
        self.assertEqual((receipt["status"], receipt["outcome"], receipt["executedTests"]), (5, "failed", 1))
        log, receipt = self.lane_files("mixed", "overdue")
        self.assertIn("waiting", log)
        self.assertEqual((receipt["status"], receipt["outcome"], receipt["executedTests"]), (3, "unmeasured", None))
        self.assertIn("timed out after 1s", receipt["error"])
        self.assertEqual(self.lane_files("mixed", "left")[1]["outcome"], "passed")
        # The negative control: without the copy-back, the lanes' files stay in another Mac's checkout.
        shutil.rmtree(results)
        with patch.object(remote, "group_files", return_value=None):
            status, output, error = self.qk("run", "mixed")
        self.assertEqual(status, 1, output + error)
        self.assertTrue((results / "source.json").exists())
        self.assertFalse((results / "lanes").exists())
        there = self.checkout(0) / ".build/queuekeeper/mixed"
        self.assertEqual(self.lane_files("mixed", "broken", there)[1]["outcome"], "failed")

    def stop_group(self):
        """Run `qk run stalled` from a dispatcher of its own, stop it once both of the group's lanes
        run on another Mac, and return its output once it has ended."""
        markers = [self.checkout(0) / f".build/{lane}.pid" for lane in ("napper", "dozer")]
        for marker in markers: marker.unlink(missing_ok=True)
        command = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project), "run", "stalled"]
        dispatcher = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, preexec_fn=host_isolation.default_signals)
        try:
            # A bound for a busy host, not a measure: the markers end the wait.
            deadline = time.monotonic() + stretched(300)
            while not all(marker.exists() for marker in markers) and dispatcher.poll() is None \
                    and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertTrue(all(marker.exists() for marker in markers),
                            dispatcher.stdout.read().decode() if dispatcher.poll() is not None else "")
            lanes = [int(marker.read_text()) for marker in markers]
            dispatcher.send_signal(signal.SIGTERM)
            output = dispatcher.communicate(timeout=stretched(300))[0].decode()
        finally:
            if dispatcher.poll() is None:
                dispatcher.kill()
                dispatcher.communicate()
        self.assertEqual(dispatcher.returncode, -signal.SIGTERM, output)
        self.assertIn("asking fake to stop the run", output)
        for lane in lanes:
            with self.assertRaises(ProcessLookupError):
                os.kill(lane, 0)
        return output

    def test_a_stopped_group_brings_its_lanes_logs_and_receipts_back(self):
        results = self.project / ".build/queuekeeper/remote/stalled"
        output = self.stop_group()
        self.assertIn("the logs and receipts of stalled's lanes are in", output)
        for lane in ("napper", "dozer"):
            log, receipt = self.lane_files("stalled", lane)
            self.assertIn(f"{lane} started", log)
            self.assertEqual((receipt["status"], receipt["outcome"]), (None, "stopped"))
            self.assertIn("Stopped by SIGTERM", receipt["error"])
        kept = json.loads((results / "source.json").read_text())
        self.assertTrue(kept["result"]["stopped"])
        self.assertEqual(len(kept["returned"]), 4)
        # The negative control: a toolkit without the copy-back leaves the lanes' files in the second
        # Mac's checkout. The dispatcher runs the toolkit's commit, so the change is committed.
        source = self.toolkit / "src/python/queuekeeper/remote.py"
        text = source.read_text()
        source.write_text(text.replace("def group_files(config, lane):\n",
                                       "def group_files(config, lane):\n    return None\n", 1))
        self.assertNotEqual(source.read_text(), text)
        # The dispatcher wrote bytecode, which stays out of the toolkit's commit. Apple's system
        # Python uses a central cache by default; Homebrew writes an adjacent __pycache__ (#368).
        self.assertTrue(Path(importlib.util.cache_from_source(str(source.resolve()))).is_file())
        commit_all(self.toolkit)
        self.assertNotIn("__pycache__", git(self.toolkit, "ls-files"))
        shutil.rmtree(results)
        self.stop_group()
        self.assertTrue(json.loads((results / "source.json").read_text())["result"]["stopped"])
        self.assertFalse((results / "lanes").exists())
        there = self.checkout(0) / ".build/queuekeeper/stalled"
        self.assertEqual(self.lane_files("stalled", "napper", there)[1]["outcome"], "stopped")

    def test_serial_runs_a_groups_lanes_in_turn_on_the_farm_mac_and_counts_for_no_commit(self):
        # Only a group runs in turn: anything else is refused before anything is sent.
        status, output, error = self.qk("remote", "run", "--serial", "check")
        self.assertEqual(status, 2, output + error)
        self.assertIn("--serial runs a lane group, and check is not one", error)
        self.assertTrue(self.nothing_sent())
        results = self.project / ".build/queuekeeper/remote/turns"
        status, output, error = self.qk("remote", "run", "--serial", "turns")
        self.assertEqual(status, 0, output + error)
        kept = json.loads((results / "source.json").read_text())
        self.assertEqual((kept["work"], kept["serial"]), (["run", "--here", "--serial", "turns"], True))
        # Another Mac ran the lanes one at a time, under its own admission, and each came back.
        self.assertEqual(kept["result"]["receipt"]["jobs"], 1)
        self.assertIn("heavy: slot", error)
        self.assertIn(f"{self.checkout(0)} at {self.commit[:12]}", error)
        self.assertIn("first running: False", self.lane_files("turns", "second")[0])
        self.assertEqual([self.lane_files("turns", lane)[1]["outcome"] for lane in ("first", "second")],
                         ["passed", "passed"])
        # The serial reference is no pass of the group's.
        self.assertEqual(self.qk("remote", "passed", "turns")[0], 1)
        # The negative control: without --serial, another Mac runs them side by side, and their pass counts.
        status, output, error = self.qk("remote", "run", "turns")
        self.assertEqual(status, 0, output + error)
        kept = json.loads((results / "source.json").read_text())
        self.assertEqual((kept["work"], kept["result"]["receipt"]["jobs"]), (["run", "--here", "turns"], 2))
        self.assertNotIn("serial", kept)
        self.assertEqual(self.qk("remote", "passed", "turns")[0], 0)


if __name__ == "__main__":
    unittest.main()

"""RemoteProgressTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). What a run on another
Mac shows while it runs: progress, stages, status and clocks."""
import contextlib
from io import StringIO
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import cli, config, lane_results, lane_timing, processes, remote
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support.remote_farm import RemoteCase, commit_all

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


class RemoteProgressTests(RemoteCase):
    """What a run on another Mac shows while it runs: progress, stages, status and clocks."""

    def narrated(self, ready, *arguments, lane="narrated"):
        """Dispatch a fixture with frequent heartbeats, releasing it once ready(stderr so far) holds:
        (status, stderr while the lane still ran, the whole stderr). A lane that is never released exits 9."""
        error, during = StringIO(), []
        release = Path(self.temp.name) / "narrated-release"
        def watch():
            deadline = time.monotonic() + stretched(55)
            while time.monotonic() < deadline and not ready(error.getvalue()): time.sleep(0.02)
            during.append(error.getvalue())
            release.touch()
        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        with patch.object(remote, "PROGRESS_INTERVAL", 0.2), contextlib.redirect_stdout(StringIO()), \
                contextlib.redirect_stderr(error):
            status = cli.main(["--project", str(self.project), "remote", "run", lane, *arguments])
        watcher.join()
        return status, during[0], error.getvalue()

    def test_a_lanes_progress_and_a_growing_log_show_while_it_runs_on_the_farm_mac(self):
        status, during, error = self.narrated(lambda said: "Testing: iPad" in said and "its log grew by" in said,
                                              "--", "growing")
        self.assertEqual(status, 0, error)
        # Each while the lane still ran, which only seeing them released, with when each came, in the lane's order.
        stamp = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
        relayed = re.findall(rf"^remote: progress {stamp}: (.*)$", during, re.M)
        self.assertEqual(relayed, ["Taking: a iPhone member", "TOOK iPhone-17-Pro (ABC), erased",
                                   "Passed: iPhone-17-Pro, narrated: executed 6 tests",
                                   "Testing: iPad-Pro-11, narrated (DEF)"], during)
        self.assertRegex(during, rf"(?m)^remote: clock {stamp}: narrated's log is arriving: its timeout is 1234s; ")
        self.assertRegex(during, rf"(?m)^remote: heartbeat {stamp}: narrated on fake, \S+ in: its log grew by \d+ lines?, "
                                 r"the latest \S+ ago; last progress line \S+ ago: Testing: iPad-Pro-11, narrated \(DEF\)$")
        # What another Mac wrote is kept as it wrote it, and no reader of this output finds a count or a wait in it.
        results = self.project / ".build/queuekeeper/remote/narrated"
        log, output = (results / "run.log").read_text(), (results / "output.log").read_text()
        self.assertIn("Passed: iPhone-17-Pro, narrated: Executed 6 tests", log)
        self.assertEqual(lane_results.counted(log), (6, 0))
        for kind in ("progress", "heartbeat", "clock"): self.assertNotIn(f"remote: {kind} ", log + output)
        self.assertIsNone(lane_results.counted(error), error)
        self.assertEqual(lane_results.unmeasured_tests(error), [])

    def test_a_run_whose_log_stops_growing_claims_no_progress(self):
        # The negative control: the lane runs on, connected, and writes nothing more.
        status, during, error = self.narrated(lambda said: said.count("its log has not grown") >= 3)
        self.assertEqual(status, 0, error)
        beats = re.findall(r"^remote: heartbeat .*$", during, re.M)
        stalled = [index for index, beat in enumerate(beats) if "its log has not grown for" in beat]
        self.assertGreaterEqual(len(stalled), 3, during)
        # Once it stops, every heartbeat says so, and none says the log grew, however long the connection stays open.
        self.assertEqual(stalled, list(range(stalled[0], len(beats))), during)
        for beat in beats[stalled[0]:]:
            self.assertNotIn("grew", beat)
            self.assertIn("last progress line", beat)
            self.assertIn("Testing: iPad-Pro-11", beat)
        # No line of the lane's after the last it wrote, and the ordinary one is not progress.
        relayed = re.findall(r"^remote: progress \S+: (.*)$", during, re.M)
        self.assertEqual(len(relayed), 4, during)
        self.assertNotIn("an ordinary line", during)

    def test_a_group_heartbeat_names_the_running_member_and_its_reported_device_stage(self):
        active = "members reported started, with no end yet: narrated"
        stage = "last stage Testing: iPad-Pro-11"
        status, during, error = self.narrated(lambda said: stage in said, lane="narrated-pair")
        self.assertEqual(status, 0, error)
        self.assertRegex(during, rf"(?m)^remote: heartbeat .* narrated-pair on fake, .*{active} \([^\n]+ ago; "
                                 rf"{stage}, [^\n]+ ago\)$")
        self.assertRegex(during, r"member end reports: 1 of 2, latest left \(pass, [^\n]+ ago\)")
        self.assertRegex(during, r"(?m)^remote: progress \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ: "
                                 r"narrated: Testing: iPad-Pro-11$")
        # Complete logs come back separately. Only the known stage and device kind arrived live.
        self.assertNotIn("(DEF)", during)
        self.assertNotIn("an ordinary line", during)
        self.assertIsNone(lane_results.counted(during))
        files = self.project / ".build/queuekeeper/remote/narrated-pair/lanes"
        self.assertIn("Ran 2 tests", (files / "left.log").read_text())
        self.assertIn("Testing: iPad-Pro-11, narrated (DEF)", (files / "narrated.log").read_text())

    def test_an_independent_lookup_reads_a_remote_direct_stage_by_run_id(self):
        command = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project), "run", "--status"]
        lookups = []
        def ready(output):
            if "narrated: Testing: iPad-Pro-11" not in output: return False
            listing = subprocess.run([*command, "narrated-pair"], capture_output=True, text=True)
            lookups.append(listing)
            if (match := re.search(r"run ([0-9a-f]{32})", listing.stdout)) is not None:
                lookups.append(subprocess.run([*command, "--run-id", match[1], "narrated-pair"],
                                              capture_output=True, text=True))
            return True
        status, _, error = self.narrated(ready, lane="narrated-pair")
        self.assertEqual(status, 0, error)
        listing, exact = lookups
        self.assertEqual((listing.returncode, exact.returncode), (0, 0), listing.stderr + exact.stderr)
        self.assertEqual(exact.stdout, listing.stdout)
        self.assertIn("narrated-pair on fake: receiver reported progress", exact.stdout)
        self.assertIn("Last reported stage: narrated: Testing: iPad-Pro-11", exact.stdout)
        self.assertNotIn("(DEF)", exact.stdout)
        self.assertEqual(subprocess.run([*command, "narrated-pair"], capture_output=True).returncode, 1)

    def test_exact_status_ignores_the_overwritten_log_of_overlapping_local_runs(self):
        base = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project), "run"]
        release = Path(self.temp.name) / "narrated-release"
        shared_log = self.project / ".build/queuekeeper/narrated/run.log"
        admitted = "narrated on this Mac: admitted (run "
        with contextlib.ExitStack() as stack:
            processes = [stack.enter_context(subprocess.Popen([*base, "--here", "narrated"], stdout=subprocess.PIPE,
                                                               stderr=subprocess.PIPE, text=True)) for _ in range(2)]
            try:
                deadline = time.monotonic() + stretched(25)
                while time.monotonic() < deadline:
                    listing = subprocess.run([*base, "--status", "narrated"], capture_output=True, text=True)
                    if listing.stdout.count(admitted) == 2 and shared_log.is_file():
                        original = shared_log.read_text()
                        if "Testing: iPad-Pro-11" in original: break
                    time.sleep(0.1)
                else:
                    self.fail(listing.stdout + listing.stderr)
                # A fresh write to the shared path is still not evidence about either invocation.
                shared_log.write_text(original + "Testing: iPhone-99, overwritten stage\n")
                ids = re.findall(r"run ([0-9a-f]{32})", listing.stdout)
                self.assertEqual(len(set(ids)), 2)
                for selected in ids:
                    exact = subprocess.run([*base, "--status", "--run-id", selected, "narrated"],
                                           capture_output=True, text=True)
                    self.assertEqual(exact.returncode, 0, exact.stderr)
                    self.assertEqual(exact.stdout.strip(), f"{admitted}{selected})")
            finally:
                release.touch()
                for process in processes:
                    out, error = process.communicate(timeout=stretched(12))
                    self.assertEqual(process.returncode, 0, out + error)

    def test_a_passing_whole_direct_run_records_its_slowest_step_which_the_next_runs_clock_names(self):
        settings = self.project / "queuekeeper.json"
        config = json.loads(settings.read_text())
        config["lanes"]["steps"] = {"command": [sys.executable, "-c", "print('TEST one'); print('PASS one')"],
                                    "timeout": 900, "testAllowance": 600}
        settings.write_text(json.dumps(config))
        commit_all(self.project)
        status, output, error = self.qk("remote", "run", "steps")
        self.assertEqual(status, 0, output + error)
        self.assertIn("its timeout is 900s and its declared test allowance is 600s;", error)
        self.assertNotIn("slowest", error)
        steps = [entry for entry in lane_timing.read() if entry.get("event") == "step"]
        self.assertEqual([(entry["lane"], entry["host"]) for entry in steps], [("steps", "fake")], steps)
        status, output, error = self.qk("remote", "run", "steps", "--", "chosen")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(len([entry for entry in lane_timing.read() if entry.get("event") == "step"]), 1,
                         "a run with arguments measures nothing")
        for _ in range(lane_timing.FEWEST): lane_timing.record_step(steps[0]["project"], "steps", "fake", 75)
        status, output, error = self.qk("remote", "run", "steps")
        self.assertEqual(status, 0, output + error)
        self.assertIn("slowest measured step, 1m 15s over its last 6 passing runs there", error)

    def test_the_remote_clock_reports_the_scaled_limit_and_appended_simulator_allowance(self):
        launcher = self.project / "scripts/qk"
        launcher.parent.mkdir()
        launcher.write_text("print('TEST simulated')\nprint('Repeat series: asked 3 repeats')\n")
        settings = self.project / "queuekeeper.json"
        config = json.loads(settings.read_text())
        config["lanes"]["pool"] = {"command": [sys.executable, "scripts/qk", "apple", "simulator-tests", "--scheme", "A",
                                              "--runtime", "iOS-27-2", "--device", "iPhone-17-Pro"],
                                   "timeout": 900}
        settings.write_text(json.dumps(config))
        commit_all(self.project)
        receipt = self.project / ".build/queuekeeper/remote/pool/source.json"
        for command in (("remote", "run", "pool", "--", "--repeat", "3", "--test-allowance", "45"),
                        ("run", "--repeat", "3", "pool", "--", "--test-allowance=45")):
            with self.subTest(command=command):
                status, output, error = self.qk(*command)
                self.assertEqual(status, 0, output + error)
                self.assertIn("its timeout is 2700s and the default test allowance is set to 45s;", error)
                self.assertEqual(json.loads(receipt.read_text())["result"]["receipt"]["timeout"], 2700)


if __name__ == "__main__":
    unittest.main()

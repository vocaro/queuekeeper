"""Which tests a lane must run and how it reports counts and timeouts."""
import contextlib
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- protect host services before test imports
from host_isolation import stretched
from queuekeeper import cli, config, lane_results, offload_host, processes, remote


class LaneResultTests(unittest.TestCase):
    def run_lane(self, directory, *arguments):
        with patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stderr(StringIO()) as error:
            cli.main(["--project", directory, "run", *arguments])
        return error.getvalue()

    def test_lane_arguments_reach_its_command_and_a_filtered_run_needs_a_test_or_its_expected_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Reports one executed test for each argument it receives.
            count = [sys.executable, "-c", "import sys; print('Ran', len(sys.argv) - 1, 'tests')"]
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                "test": {"command": count, "minimumTests": 5}, "check": {"command": [sys.executable, "-c", "pass"]}}}))
            cases = [(["test"], 2, None),  # the whole lane still needs its minimumTests
                     (["test", "--", "a", "b"], 0, ["a", "b"]),
                     (["test", "--expect", "2", "--", "a", "b"], 0, ["a", "b"]),
                     (["--expect", "2", "test", "--", "a", "b"], 0, ["a", "b"]),
                     (["test", "--expect", "3", "--", "a", "b"], 2, ["a", "b"]),
                     (["test", "--expect", "1", "--", "a", "b"], 2, ["a", "b"]),
                     (["test", "--", "a", "--", "b"], 0, ["a", "--", "b"]),
                     (["test", "--expect", "0", "--", "a"], 2, "not run"),
                     (["check", "--", "x"], 0, ["x"])]  # a lane without minimumTests counts no tests
            for arguments, status, passed in cases:
                with self.subTest(arguments):
                    receipt = root / ".build/queuekeeper" / arguments[arguments[0] == "--expect" and 2] / "source.json"
                    receipt.unlink(missing_ok=True)
                    with patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stderr(StringIO()) as error:
                        self.assertEqual(cli.main(["--project", directory, "run", *arguments]), status, error.getvalue())
                    if passed == "not run":
                        self.assertFalse(receipt.exists())
                        continue
                    recorded = json.loads(receipt.read_text())
                    self.assertEqual(recorded["arguments"], passed or [])
                    self.assertEqual(recorded["command"][3:], passed or [])
            self.assertIn("Expected exactly 3 executed tests; observed 2", self.run_lane(directory, "test", "--expect", "3", "--", "a", "b"))
            for arguments in [["run", "test", "-k", "x"], ["doctor", "--", "x"]]:
                with self.subTest(arguments), self.assertRaises(SystemExit), contextlib.redirect_stderr(StringIO()):
                    cli.main(["--project", directory, *arguments])

    def test_a_lane_that_says_its_count_is_exact_fails_when_it_runs_more_tests_than_its_minimum(self):
        """ExampleApp's navigation-keys had a minimumTests of 1 and ran 5, so four of its tests could have stopped
        running with nothing said, and a test another landing added left seven lanes' floors short
        (vocaro/queuekeeper#77)."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Reports one executed test for each argument it receives, one of them skipped where an argument is "skip".
            count = [sys.executable, "-c", "import sys; n = len(sys.argv) - 1; "
                     "print('Ran', n, 'tests\\n\\nOK' + (' (skipped=1)' if 'skip' in sys.argv else ''))"]
            def lane(*selected, **keys):
                return {"command": [*count, *selected], "minimumTests": 2, **keys}
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                "floor": lane("a", "b", "c"), "exact": lane("a", "b", exactTests=True),
                "grown": lane("a", "b", "c", exactTests=True), "shrunk": lane("a", exactTests=True),
                "skipped": lane("a", "b", "skip", exactTests=True), "unasked": lane("a", "b", "c", exactTests=False),
                "group": {"parallel": ["grown"]}}}))
            cases = [(["floor"], 0, "passed"),  # a floor alone still passes whatever runs above it
                     (["unasked"], 0, "passed"),
                     (["exact"], 0, "passed"),
                     (["grown"], 2, "failed"),
                     (["shrunk"], 2, "failed"),
                     (["skipped"], 0, "passed"),  # a skipped test ran nothing, and two ran
                     (["grown", "--", "d"], 0, "passed"),  # arguments select part of the lane, which needs one test
                     (["grown", "--expect", "4", "--", "d"], 0, "passed"),
                     (["group"], 1, "failed")]  # a group's member is judged as it is alone, and fails its group
            for arguments, status, outcome in cases:
                with self.subTest(arguments):
                    with patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stderr(StringIO()) as error:
                        self.assertEqual(cli.main(["--project", directory, "run", *arguments]), status, error.getvalue())
                    recorded = json.loads((root / ".build/queuekeeper" / arguments[0] / "source.json").read_text())
                    self.assertEqual(recorded["outcome"], outcome)
            said = self.run_lane(directory, "grown")
            self.assertIn('queuekeeper: Expected exactly 2 executed tests; observed 3. The lane says "exactTests": true, so '
                          "its minimumTests, 2, is the count of the tests it selects: if these 3 are the tests it should "
                          "run, set its minimumTests to 3, and otherwise correct what it selects\n", said)
            recorded = json.loads((root / ".build/queuekeeper/grown/source.json").read_text())
            self.assertEqual(recorded["exitStatus"], 0)
            self.assertIn("Expected exactly 2 executed tests; observed 3", recorded["error"])
            self.assertIn("Expected exactly 2 executed tests; observed 1. The lane says", self.run_lane(directory, "shrunk"))
            # The key is true or false, and makes exact the minimumTests the lane gives.
            for keys, message in (({"minimumTests": 2, "exactTests": "yes"}, "gate.exactTests must be true or false"),
                                  ({"exactTests": True}, "gate.exactTests needs the lane's minimumTests"),
                                  ({"exactTests": False}, None)):
                (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                    "gate": {"command": count, **keys}}}))
                with self.subTest(keys):
                    if message is None: config.load(root)
                    else:
                        with self.assertRaisesRegex(ValueError, message): config.load(root)
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                "gate": lane(), "group": {"parallel": ["gate"], "exactTests": True}}}))
            with self.assertRaisesRegex(ValueError, "Lane group group takes only"): config.load(root)

    def test_a_lane_with_no_minimum_still_fails_a_run_whose_counted_tests_all_skipped_or_none_ran(self):
        """A lane needs no minimumTests to catch a gate that tested nothing: a log that reports a count must report a
        test that ran. A lane whose log reports no count, such as a spelling check, is held to none."""
        with tempfile.TemporaryDirectory() as directory:
            def lane(output):
                return {"command": [sys.executable, "-c", f"print({output!r})"]}
            (Path(directory) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                "none": lane("Ran 0 tests"), "skipped": lane("Ran 2 tests\n\nOK (skipped=2)"),
                "ran": lane("Ran 2 tests\n\nOK (skipped=1)"), "uncounted": lane("no misspellings"),
                # cargo test's line for each test binary (vocaro/queuekeeper#366).
                "cargo": lane("test result: ok. 3 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out\n"
                              "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out"),
                "cargo-none": lane("test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 2 filtered out")}}))
            for name, status, said in [("none", 2, "Expected at least 1 executed tests; observed 0"),
                                       ("cargo-none", 2, "Expected at least 1 executed tests; observed 0"),
                                       ("cargo", 0, None),
                                       ("skipped", 2, "observed 0 (2 skipped, which do not count)"),
                                       ("ran", 0, None), ("uncounted", 0, None)]:
                with self.subTest(name), patch.object(cli, "source_identity", return_value={}), \
                        contextlib.redirect_stderr(StringIO()) as error:
                    self.assertEqual(cli.main(["--project", directory, "run", name]), status, error.getvalue())
                    recorded = json.loads((Path(directory) / ".build/queuekeeper" / name / "source.json").read_text())
                    if said: self.assertIn(said, recorded["error"])
                    # The receipt keeps the counts the log reports, which a later run is held to (count_history).
                    if name == "ran": self.assertEqual(recorded["tests"], {"executed": 1, "skipped": 1})
                    if name == "cargo": self.assertEqual(recorded["tests"], {"executed": 3, "skipped": 1})
                    if name == "uncounted": self.assertNotIn("tests", recorded)

    def test_a_whole_run_that_executed_fewer_tests_than_its_last_pass_on_main_fails_without_a_minimum(self):
        """Projects committed about 100 edits to their lanes' minimumTests in seven weeks, the floor following the
        tests. A whole run is held to the count of its lane's last passing whole run on main on this Mac instead."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*arguments):
                return subprocess.run(["git", "-C", directory, "-c", "user.name=Test", "-c", "user.email=t@example.com",
                                       *arguments], check=True, capture_output=True, text=True).stdout.strip()
            git("init", "-q", "-b", "main")
            (root / ".gitignore").write_text(".build/\n")
            count = [sys.executable, "-c", "import pathlib; print('Ran', pathlib.Path('count.txt').read_text().strip(), 'tests')"]
            # cargo test's line for each test binary: the count's tests in one, none in a documentation test's.
            cargo = [sys.executable, "-c", "import pathlib; n = pathlib.Path('count.txt').read_text().strip(); "
                     "line = 'test result: ok. {} passed; 0 failed; 0 ignored; 0 measured; 0 filtered out'; "
                     "print(line.format(n)); print(line.format(0))"]
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                "test": {"command": count}, "exact": {"command": count, "minimumTests": 4, "exactTests": True},
                "cargo": {"command": cargo}}}))
            def landed(tests, message="state"):
                (root / "count.txt").write_text(f"{tests}\n")
                git("add", "-A")
                git("commit", "-q", "--allow-empty", "-m", message)
                return git("rev-parse", "HEAD")
            def run(*arguments):
                with patch.object(cli, "refresh_policy", return_value="policy"), \
                        contextlib.redirect_stderr(StringIO()) as error:
                    status = cli.main(["--project", directory, "run", *arguments])
                lane = arguments[0]
                return status, error.getvalue(), json.loads((root / ".build/queuekeeper" / lane / "source.json").read_text())
            first = landed(5)
            # The pass kept by commit, as keep_here keeps one where the toolkit has no working changes.
            for lane in ("test", "exact", "cargo"):
                (remote.store(root) / first).mkdir(parents=True, exist_ok=True)
                (remote.store(root) / first / f"{lane}.json").write_text(json.dumps({
                    "ranOn": remote.HERE, "commit": first, "head": first, "lane": lane, "arguments": [],
                    "result": {"exitStatus": 0, "outcome": "passed", "stopped": False,
                               "receipt": {"mac": offload_host.mac_name(), "tests": {"executed": 5, "skipped": 0}}}}))
            landed(4)
            status, said, recorded = run("test")
            self.assertEqual((status, recorded["outcome"]), (2, "failed"), said)
            words = (f"test executed 4 tests, 1 fewer than the 5 its last passing whole run on {offload_host.mac_name()} "
                     f"executed at {first[:12]}")
            self.assertIn(words, said)
            self.assertIn("add the trailer `Tests-Removed: test` to a commit after", recorded["error"])
            self.assertEqual(recorded["tests"], {"executed": 4, "skipped": 0})
            # cargo test's count is held to its last pass alike (vocaro/queuekeeper#366).
            status, said, recorded = run("cargo")
            self.assertEqual((status, recorded["outcome"], recorded["tests"]), (2, "failed", {"executed": 4, "skipped": 0}),
                             said)
            self.assertIn("cargo executed 4 tests, 1 fewer than the 5", said)
            # A run with arguments selects part of the lane, and is compared with no whole run.
            self.assertEqual(run("test", "--", "x")[0], 0)
            # A lane that says its count is exact is held to that count alone.
            self.assertEqual(run("exact")[0], 0)
            # Additions need nothing.
            landed(9)
            self.assertEqual(run("test")[0], 0)
            # A commit that says its tests were removed lets the count fall.
            landed(4, "Remove a test\n\nTests-Removed: test")
            status, said, recorded = run("test")
            self.assertEqual((status, recorded["outcome"]), (0, "passed"), said)
            # Against the pass of 9 when this toolkit's tree is clean, which keeps it; else against the first's 5.
            self.assertRegex(said, r"test executed 4 tests, \d+ fewer than the (9|5) its last passing whole run on .*"
                                   r"/test\.json\), which a commit since says with Tests-Removed: test")

    def test_whole_parallel_and_serial_groups_hold_each_member_to_its_own_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*arguments):
                return subprocess.run(["git", "-C", directory, "-c", "user.name=Test", "-c", "user.email=t@example.com",
                                       *arguments], check=True, capture_output=True, text=True).stdout.strip()
            git("init", "-q", "-b", "main")
            (root / ".gitignore").write_text(".build/\n")
            def counter(name):
                return {"command": [sys.executable, "-c",
                                    f"from pathlib import Path; print('Ran', Path({name!r}).read_text(), 'tests')"]}
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                "ios": counter("ios"), "mac": counter("mac"), "suites": {"parallel": ["ios", "mac"]},
                "gate": {"command": ["sh", "-c", '"$0" "$1" --project . run --here suites; status=$?; '
                                     'cat .build/queuekeeper/suites/lanes/ios.log .build/queuekeeper/suites/lanes/mac.log; '
                                     'exit "$status"', sys.executable, str(config.TOOLKIT_ROOT / "bin/qk")]}}}))
            def landed(ios, mac, message="state"):
                (root / "ios").write_text(str(ios))
                (root / "mac").write_text(str(mac))
                git("add", "-A")
                git("commit", "-q", "--allow-empty", "-m", message)
                return git("rev-parse", "HEAD")
            def identity(path):
                value = config.source_identity(path)
                if path == config.TOOLKIT_ROOT: value["workingChangesSHA256"] = remote.CLEAN
                return value
            def run(*arguments):
                with patch.object(cli, "source_identity", side_effect=identity), \
                        patch.object(cli, "refresh_policy", return_value="policy"), \
                        contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
                    status = cli.main(["--project", directory, "run", "--here", *arguments])
                return status, output.getvalue() + error.getvalue()
            first = landed(5, 3)
            baseline = remote.store(root) / first / "suites.json"
            self.assertEqual(run("suites", "--", "ios")[0], 0)
            self.assertFalse(baseline.exists())
            self.assertEqual(run("--serial", "suites")[0], 0)
            self.assertFalse(baseline.exists())
            self.assertEqual(run("suites")[0], 0)
            saved = json.loads(baseline.read_text())
            self.assertEqual(saved["result"]["receipt"]["lanes"]["ios"]["executedTests"], 5)

            # A new Mac uses the selected count from the other Mac's receipt.
            saved["result"]["receipt"]["mac"] = "Other Mac"
            baseline.write_text(json.dumps(saved))
            fell = landed(4, 4, "Wrong name\n\nTests-Removed: suites")
            self.assertEqual(run("suites", "--", "ios")[0], 0)
            self.assertFalse((remote.store(root) / fell / "suites.json").exists())
            for command in (("suites",), ("--serial", "suites"), ("gate",)):
                with self.subTest(command=command):
                    status, said = run(*command)
                    if command == ("gate",):
                        said += (root / ".build/queuekeeper/gate/run.log").read_text()
                    self.assertEqual(status, 1, said)
                    self.assertIn("ios executed 4 tests, 1 fewer than the 5", said)
                    self.assertIn("held to Other Mac's", said)
                    self.assertIn("Tests-Removed: ios", said)
            member = json.loads((root / ".build/queuekeeper/suites/lanes/ios.json").read_text())
            self.assertEqual((member["outcome"], member["executedTests"]), ("failed", 4))
            landed(4, 4, "Remove an iOS test\n\nTests-Removed: ios")
            status, said = run("suites")
            self.assertEqual(status, 0, said)
            self.assertIn("which a commit since says with Tests-Removed: ios", said)

    def test_a_lane_that_declares_no_timeout_is_stopped_at_engs_default(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # The quick lane runs under the same default as the hung one, so the limit leaves it room on a host
            # slowed in a way the load does not show. The hung one sleeps twenty times as long and would exit 0
            # if nothing stopped it: its sleep, not a ceiling on this test's elapsed time, is the bound. At a load
            # of at most one per core, where stretched(30) is 30, this test took 37.5 s on another Mac (#319).
            limit = round(stretched(3))
            lanes = {"hung": {"command": [sys.executable, "-c", f"import time; time.sleep({20 * limit})"]},
                     "quick": {"command": [sys.executable, "-c", "print('Ran 1 test')"]},
                     "both": {"parallel": ["hung", "quick"]}}
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": lanes}))
            with patch.object(processes, "DEFAULT_LIMIT", limit), contextlib.redirect_stdout(StringIO()):
                for name, status in (("hung", lane_results.UNMEASURED), ("quick", 0), ("both", lane_results.UNMEASURED)):
                    with self.subTest(name), patch.object(cli, "source_identity", return_value={}), \
                            contextlib.redirect_stderr(StringIO()) as error:
                        self.assertEqual(cli.main(["--project", directory, "run", name]), status, error.getvalue())
            stopped = f"timed out after {limit:g}s"
            recorded = json.loads((root / ".build/queuekeeper/hung/source.json").read_text())
            self.assertEqual((recorded["outcome"], recorded["timeout"]), ("unmeasured", limit))
            self.assertIn(stopped, recorded["error"])
            self.assertEqual(json.loads((root / ".build/queuekeeper/quick/source.json").read_text())["outcome"], "passed")
            members = {name: json.loads((root / f".build/queuekeeper/both/lanes/{name}.json").read_text())
                       for name in ("hung", "quick")}
            self.assertEqual({name: member["outcome"] for name, member in members.items()},
                             {"hung": "unmeasured", "quick": "passed"})
            self.assertIn(stopped, members["hung"]["error"])

    def test_a_lane_that_reports_an_unmeasured_test_or_reaches_its_timeout_is_unmeasured(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unmeasured = "/p/T.swift:6: -[P.T testA] : Test skipped - Unmeasured: the 80 s backstop passed"
            def lane(output, status=0, **options):
                return {"command": [sys.executable, "-c", f"import sys; print({output!r}); sys.exit({status})"], **options}
            lanes = {"unmeasured": lane(f"{unmeasured}\nRan 2 tests"),
                     "skipped": lane("/p/T.swift:6: -[P.T testA] : Test skipped - needs a Mac\nRan 2 tests"),
                     # A lane that exits 3 itself may not have run every test.
                     "short": lane("Ran 1 test", 3, minimumTests=2),
                     "short-passed": lane("Ran 1 test", minimumTests=2),
                     # A test the host left unmeasured ran nothing, so a run it leaves short stays unmeasured.
                     "short-unmeasured": lane(f"{unmeasured}\nRan 2 tests\n\nOK (skipped=1)", minimumTests=2),
                     "failed": lane(f"{unmeasured}\nRan 2 tests", 1),
                     # Fixed: the slow lane's 1 s timeout is the behavior under test; the others have none.
                     "slow": {"command": [sys.executable, "-c", "import time; time.sleep(60)"], "timeout": 1}}
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": lanes}))
            # The outcome is the lane's verdict: a zero exit that ran too few tests failed.
            cases = {"unmeasured": (3, "unmeasured"), "skipped": (0, "passed"), "short": (3, "unmeasured"),
                     "short-passed": (2, "failed"), "short-unmeasured": (3, "unmeasured"), "failed": (1, "failed"),
                     "slow": (3, "unmeasured")}
            for name, (status, outcome) in cases.items():
                with self.subTest(name):
                    with patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stderr(StringIO()) as error:
                        self.assertEqual(cli.main(["--project", directory, "run", name]), status, error.getvalue())
                    recorded = json.loads((root / ".build/queuekeeper" / name / "source.json").read_text())
                    self.assertEqual(recorded.get("outcome"), outcome)
            recorded = json.loads((root / ".build/queuekeeper/unmeasured/source.json").read_text())
            self.assertEqual((recorded["exitStatus"], recorded["unmeasured"]), (0, [unmeasured]))
            self.assertIn("timed out after 1s", json.loads((root / ".build/queuekeeper/slow/source.json").read_text())["error"])
            recorded = json.loads((root / ".build/queuekeeper/short-passed/source.json").read_text())
            self.assertEqual(recorded["exitStatus"], 0)
            self.assertIn("Expected at least 2 executed tests; observed 1", recorded["error"])
            self.assertIn("Expected at least 2 executed tests; observed 1", self.run_lane(directory, "short"))

"""Lane argument restrictions and the counts expected from a repeat series."""
import contextlib
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- protect host services before test imports
from test_support import apple_host  # noqa: F401 -- registers Apple, Mobile and Mac desktop
from queuekeeper import cli, config, lane_results


class LaneArgumentTests(unittest.TestCase):
    def test_a_lane_that_takes_no_arguments_refuses_them_before_anything_runs_or_is_sent(self):
        """ExampleApp's ways-in on 2026-11-13 refused two -only-testing arguments in its own script, after the run had
        been staged and sent to another Mac (vocaro/queuekeeper#137)."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ran = root / "ran"
            touch = [sys.executable, "-c", f"import pathlib; pathlib.Path({str(ran)!r}).touch()"]
            def configure(**keys):
                (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                    "ways-in": {"command": touch, **keys}}}))
            def run(*arguments):
                ran.unlink(missing_ok=True)
                with patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stderr(StringIO()) as error, \
                        patch.object(cli.lane_wait, "begin", wraps=cli.lane_wait.begin) as begun, \
                        patch.object(cli.remote, "first", wraps=cli.remote.first) as offered:
                    status = cli.main(["--project", directory, "run", "ways-in", *arguments])
                return status, error.getvalue().splitlines(), ran.exists(), begun.called or offered.called
            configure(arguments=False)
            for arguments in (["--", "-only-testing:UITests/WaysInTests/testOne", "two words"], ["--repeat", "2"]):
                with self.subTest(arguments):
                    status, said, started, placed = run(*arguments)
                    self.assertEqual((status, started, placed), (2, False, False), said)
                    self.assertFalse((root / ".build/queuekeeper/ways-in").exists())
                    self.assertEqual(said[-1], "qk run ways-in: not run (exit 2); no tests ran")
            status, said, started, placed = run("--", "-only-testing:UITests/WaysInTests/testOne", "two words")
            self.assertEqual(said[-2], "queuekeeper: ways-in takes no arguments, as its lane says (\"arguments\": false), and was "
                                       "given -only-testing:UITests/WaysInTests/testOne 'two words'; nothing ran. Run it "
                                       "without them: qk run ways-in")
            # Without arguments it runs, and a lane that says true, or nothing, takes them as before.
            self.assertEqual(run()[::2], (0, True))
            for keys in ({"arguments": True}, {}):
                configure(**keys)
                self.assertEqual(run("--", "x")[::2], (0, True), keys)
            # The key is true or false, and a lane's alone: a group already takes none.
            configure(arguments="no")
            with self.assertRaisesRegex(ValueError, "ways-in.arguments must be true or false"): config.load(root)
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                "ways-in": {"command": touch}, "group": {"parallel": ["ways-in"], "arguments": False}}}))
            with self.assertRaisesRegex(ValueError, "Lane group group takes only"): config.load(root)

    def test_an_expect_mismatch_says_the_counts_executed_and_skipped_and_that_skipped_tests_do_not_count(self):
        """On 2026-11-15 three of ten ExampleLibrary subagents counted a filter's skipping tests in --expect: 675 asked for 673
        executed and 2 skipped. Each run ended unmeasured or failed, and was run again without the output saying which
        count --expect meant (vocaro/queuekeeper#181)."""
        with tempfile.TemporaryDirectory() as directory:
            # unittest's lines for one test per argument, those named skip skipped.
            count = [sys.executable, "-c", "import sys; n = len(sys.argv) - 1; s = sys.argv.count('skip'); "
                     "print('Ran', n, 'tests'); print(f'OK (skipped={s})' if s else 'OK')"]
            series = [sys.executable, "-c", "print('Repeat series: asked 2 repeats of X (2 runs); runs: 2 passed'); "
                      "print('Ran 6 tests'); print('OK')"]
            (Path(directory) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                "test": {"command": count, "minimumTests": 1}, "series": {"command": series, "minimumTests": 1}}}))
            rule = "counts executed tests, not skipped or canceled ones"
            cases = [(["--expect", "3", "test", "--", "a", "b", "skip"], lane_results.UNMEASURED,
                      [f"--expect 3 {rule}: 2 executed and 1 skipped, 3 selected, 1 fewer executed than the 3 expected. "
                       "The 1 skipped did not run, so the run is unmeasured: if they are meant to skip here, --expect 2 "
                       "counts the tests that ran"]),
                     (["--expect", "4", "test", "--", "a", "b", "skip"], 2,
                      [f"--expect 4 {rule}: 2 executed and 1 skipped, 3 selected, 2 fewer executed than the 4 expected. "
                       "If these are the tests meant, --expect 2 is their count"]),
                     (["--expect", "1", "test", "--", "a", "b"], 2,
                      [f"--expect 1 {rule}: 2 executed, 1 more executed than the 1 expected. If these are the tests "
                       "meant, --expect 2 is their count"]),
                     (["--expect", "1", "test", "--", "skip"], lane_results.UNMEASURED,
                      [f"--expect 1 {rule}: 0 executed and 1 skipped, 1 selected, 1 fewer executed than the 1 expected"]),
                     (["--repeat", "2", "--expect", "4", "series"], 2,
                      [f"--expect 4 counts each run's executed tests, not skipped or canceled ones: 6 executed over 2 "
                       "runs, 2 fewer executed than the 8 expected. If these are the tests meant, --expect 3 is their "
                       "count"])]
            for arguments, code, said in cases:
                with self.subTest(arguments), patch.object(cli, "source_identity", return_value={}), \
                        contextlib.redirect_stderr(StringIO()) as error:
                    self.assertEqual(cli.main(["--project", directory, "run", "--here", *arguments]), code, error.getvalue())
                    for words in said: self.assertIn(words, error.getvalue())
                    lane = "series" if "series" in arguments else "test"
                    recorded = json.loads((Path(directory) / ".build/queuekeeper" / lane / "source.json").read_text())
                    cause = recorded["unmeasured"][0] if code == lane_results.UNMEASURED else recorded["error"]
                    self.assertIn(said[0], cause)

    def test_a_repeated_run_is_a_series_its_command_reports_or_it_is_unmeasured(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # A lane that reports a series of the size it was asked for, and one that ignores the ask and passes.
            reporting = [sys.executable, "-c", "import sys; n = sys.argv[sys.argv.index('--repeat') + 1]; "
                         "print(f'Repeat series: asked {n} repeats of X (3 runs); runs: 3 passed'); print('Ran 6 tests')"]
            ignoring = [sys.executable, "-c", "print('Ran 1 test')"]
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                "series": {"command": reporting, "minimumTests": 1, "timeout": 100},
                "once": {"command": ignoring, "minimumTests": 1}}}))
            def run(*arguments):
                with patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stderr(StringIO()) as error:
                    return cli.main(["--project", directory, "run", "--here", *arguments]), error.getvalue()
            status, error = run("--repeat", "3", "--erase", "--only", "T/a", "series")
            self.assertEqual(status, 0, error)
            receipt = json.loads((root / ".build/queuekeeper/series/source.json").read_text())
            self.assertEqual(receipt["arguments"], ["--repeat", "3", "--erase", "--only", "T/a"])
            self.assertEqual(receipt["timeout"], 300, "a series' lane has N times its limit")
            status, error = run("--repeat", "2", "--expect", "3", "series")
            self.assertEqual(status, 0, error)
            status, error = run("--repeat", "3", "once")
            self.assertEqual(status, lane_results.UNMEASURED, error)
            self.assertIn("reports no series of 3 runs", error)
            self.assertEqual(json.loads((root / ".build/queuekeeper/once/source.json").read_text())["outcome"], "unmeasured")
            status, error = run("once")
            self.assertEqual(status, 0, error)
            self.assertNotIn("series", error)
            for arguments, refusal in ((["--repeat", "0", "series"], "at least 1 run"),
                                       (["--repeat", "-2", "series"], "at least 1 run"),
                                       (["--erase", "series"], "give --repeat N too"),
                                       (["--only", "T/a", "series"], "give --repeat N too")):
                with self.subTest(arguments):
                    (root / ".build/queuekeeper/series/source.json").unlink(missing_ok=True)
                    status, error = run(*arguments)
                    self.assertEqual(status, 2, error)
                    self.assertIn(refusal, error)
                    self.assertFalse((root / ".build/queuekeeper/series/source.json").exists())

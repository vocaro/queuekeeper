"""How `qk emulator-tests` judges one emulator's run and keeps its results (queuekeeper_android.emulator_tests)."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401
from queuekeeper import lane_results
from queuekeeper.parallel import RESULTS_VARIABLE
from queuekeeper_android import emulator_tests, instrumentation


def run_of(*outcomes, crashed=None, expected=None):
    run = instrumentation.Run()
    run.tests = [{"test": f"a.B#t{index}", "outcome": outcome, "seconds": 1.0} for index, outcome in enumerate(outcomes)]
    run.finished, run.crashed, run.expected = crashed is None, crashed, expected
    return run


class Judging(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        args = type("Args", (), {"logs": Path(self.temp.name), "test_timeout": 60})()
        self.run = emulator_tests.Run(args, Path(self.temp.name))

    def judged(self, run, status=0):
        with contextlib.redirect_stdout(StringIO()) as output, \
                patch.dict(os.environ, {RESULTS_VARIABLE: self.temp.name}):
            self.run.result("pixel_8", run, status, Path(self.temp.name) / "pixel_8.log", 3)
        return self.run.statuses["pixel_8"], output.getvalue()

    def test_a_run_whose_tests_passed_passes_and_says_its_count(self):
        status, said = self.judged(run_of("passed", "skipped"))
        self.assertEqual(status, 0)
        self.assertEqual(lane_results.counted(said), (2, 1))
        kept = json.loads((Path(self.temp.name) / emulator_tests.KEPT / "pixel_8.json").read_text())
        self.assertEqual((kept["keptBy"], len(kept["tests"])), ("qk emulator-tests", 2))
        self.assertEqual(self.run.seconds, {"a.B": 2.0})

    def test_a_failed_test_fails_the_run_and_is_named(self):
        status, said = self.judged(run_of("passed", "failed"))
        self.assertEqual(status, 1)
        self.assertIn("FAILED a.B#t1", said)

    def test_a_crash_a_short_run_a_timeout_and_no_test_run_are_unmeasured(self):
        for run, status in ((run_of("passed", "unmeasured", crashed="Process crashed."), 0),
                            (run_of("passed", expected=3), 0), (run_of("passed"), None),
                            (run_of("skipped", "skipped"), 0)):
            with self.subTest(run=[case["outcome"] for case in run.tests], status=status):
                self.assertEqual(self.judged(run, status)[0], lane_results.UNMEASURED)

    def test_the_report_replays_only_this_runners_records_without_adding_a_test_count(self):
        self.judged(run_of("passed", "skipped", "unmeasured", crashed="Process crashed."))
        root = Path(self.temp.name)
        original = root / emulator_tests.KEPT
        other = original / "other.json"
        other.write_text(json.dumps({"keptBy": "another command"}))
        (original / "broken.json").write_text("[")
        grouped = root / "instrumented"
        grouped.mkdir()
        original.rename(grouped / emulator_tests.KEPT)

        lines = []
        emulator_tests.report(root, lines.append)
        self.assertIn("could not be read", lines[0])
        self.assertIn("pixel_8: passed 1.000s a.B#t0", lines)
        self.assertIn("pixel_8: skipped 1.000s a.B#t1", lines)
        self.assertIn("pixel_8: unmeasured 1.000s a.B#t2", lines)
        self.assertIn("pixel_8: Process crashed.", lines)
        self.assertIn("pixel_8: 1 passed, 0 failed, 1 skipped, 1 unmeasured (adb exit status 0)", lines)
        self.assertNotIn("other.json", "\n".join(lines))
        self.assertIsNone(lane_results.counted("\n".join(lines)))

        self.judged(run_of(), status=None)
        lines = []
        emulator_tests.report(root, lines.append)
        self.assertIn("pixel_8: no test outcomes recorded", lines)
        self.assertIn("pixel_8: 0 passed, 0 failed, 0 skipped, 0 unmeasured (adb exit status unavailable)", lines)


class Recording(unittest.TestCase):
    def test_a_missing_coverage_file_does_not_become_execution_data(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            args = SimpleNamespace(logs=root, record_coverage=root / "coverage", android={})
            run = emulator_tests.Run(args, root)
            run.targets["emulator-5554"] = "com.example"
            lease = SimpleNamespace(key="pixel", serial="emulator-5554")

            def instrument(*args, log, extra, **kwargs):
                self.assertEqual(extra["coverageFile"], "/data/data/com.example/qk-0000.ec")
                log.write_text("test")
                return run_of("passed"), 0

            def adb(arguments, **kwargs):
                if arguments[0] == "shell":
                    self.assertEqual(arguments, ["shell", "run-as", "com.example", "rm", "-f", "qk-0000.ec"])
                    return SimpleNamespace(returncode=0)
                self.assertEqual(arguments, ["exec-out", "run-as", "com.example", "cat", "qk-0000.ec"])
                return SimpleNamespace(stdout=b"cat: qk-0000.ec: No such file or directory")

            def result(kind, *args):
                run.statuses[kind] = 0

            with patch.object(run, "listed", return_value=["com.example.Test"]), \
                    patch.object(run, "instrument", side_effect=instrument), \
                    patch.object(emulator_tests.adb, "run", side_effect=adb), \
                    patch.object(run, "result", side_effect=result), \
                    patch.object(emulator_tests.coverage, "classfile_folders", return_value=[]):
                run.record("pixel", lease, "package", "runner")
            self.assertEqual(run.recorded["classes"], {"com.example.Test": None})
            self.assertFalse((args.record_coverage / "0000.ec").exists())


class Plans(unittest.TestCase):
    def run_parts(self, *options):
        def part(run, label, built, shard):
            observed.append((run, run.args.kinds[label], label, shard, built.result()))
            run.statuses[label] = 1 if label == "pixel_tablet-run2-2" else 0

        observed = []
        apks = ("app.apk", "tests.apk")
        with tempfile.TemporaryDirectory() as root, contextlib.redirect_stdout(StringIO()), \
                patch.object(emulator_tests.Run, "build", return_value=apks) as build, \
                patch.object(emulator_tests.Run, "part", autospec=True, side_effect=part):
            status = emulator_tests.main(["--pool", "Example", "--owner", "Test", "--logs", root, *options], root)
        build.assert_called_once()
        self.assertEqual([built for *_, built in observed], [apks] * len(observed))
        return status, observed

    def test_a_single_round_and_shard_keep_the_device_label(self):
        status, parts = self.run_parts("--device", "pixel_8", "--repeat", "1", "--shards", "1")
        self.assertEqual(status, 0)
        self.assertEqual([(kind, label, shard) for _, kind, label, shard, _ in parts], [
            ("pixel_8", "pixel_8", None),
        ])

    def test_each_round_has_distinct_labels_and_zero_based_shard_indexes(self):
        status, parts = self.run_parts("--device", "pixel_8", "--device", "pixel_tablet", "--repeat", "2", "--shards", "2")
        self.assertEqual(status, 1)
        first, second = parts[:4], parts[4:]
        self.assertIsNot(first[0][0], second[0][0])
        for number, round_parts in enumerate((first, second), start=1):
            self.assertTrue(all(run is round_parts[0][0] for run, *_ in round_parts))
            self.assertEqual(sorted((kind, label, shard) for _, kind, label, shard, _ in round_parts), [
                (kind, f"{kind}-run{number}-{shard + 1}", shard)
                for kind in ("pixel_8", "pixel_tablet") for shard in range(2)
            ])


if __name__ == "__main__":
    unittest.main()

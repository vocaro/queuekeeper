"""How `qk android emulator-tests` judges one emulator's run and keeps its results
(queuekeeper_android.emulator_tests)."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import signal
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401
from queuekeeper import lane_record, lane_results, processes
from queuekeeper.parallel import RESULTS_VARIABLE
from queuekeeper_android import emulator_tests, instrumentation
from queuekeeper_mobile import results as mobile_results, runner
from test_support import lane_record_contract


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
        self.assertEqual((kept["keptBy"], len(kept["tests"])), ("qk android emulator-tests", 2))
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


def emulator_run(root, scenario, *, crashed=(), timed_out=()):
    """Run `qk android emulator-tests`' main() over stand-ins for the pool, the build and each emulator, which streams
    `am instrument -r` output for its part of scenario. Returns its status, or None for a stopped run."""
    class Pool:
        def __init__(self, *arguments, **options): pass
        def take(self, image, kind, **options): return SimpleNamespace(key=f"member {kind}", serial=f"emulator-{kind}")
        def release(self, lease, **options): return not scenario.cleanup

    def instrument(run, kind, serial, package, instrumentation_runner, *, tests=(), log, extra=None, idle=()):
        part = serial.removeprefix("emulator-")
        found = scenario.parts[part]
        if part in scenario.unfinished: raise processes.Interrupted(signal.SIGTERM, "stand-in")
        streamed = instrumentation.Run()
        def status(test, code):
            suite, method = test.split("/")
            for line in (f"class=a.{suite}", f"test={method}", f"numtests={len(found) + (part in crashed)}"):
                streamed.feed(f"INSTRUMENTATION_STATUS: {line}", at=1.0)
            streamed.feed(f"INSTRUMENTATION_STATUS_CODE: {code}", at=1.0)
        for test, outcome in found:
            status(test, 1)
            # One that started and never ended is unmeasured.
            if outcome != "unmeasured": status(test, {"passed": 0, "failed": -2, "skipped": -3}[outcome])
        streamed.feed("INSTRUMENTATION_FAILED: Process crashed." if part in crashed else "INSTRUMENTATION_CODE: -1")
        streamed.close(at=2.0)
        log.write_text("raw\n")
        return streamed, None if part in timed_out else 0

    argv = ["--pool", "Example", "--owner", "Test", "--logs", str(root / "logs")]
    for part in scenario.parts: argv += ["--device", part]
    if scenario.repeats > 1: argv += ["--repeat", str(scenario.repeats)]
    with patch.object(emulator_tests.emulator_pool, "Pool", Pool), \
            patch.object(emulator_tests.Run, "build", return_value=("app.apk", "tests.apk")), \
            patch.object(emulator_tests.Run, "prepare", return_value=("package", "runner")), \
            patch.object(emulator_tests.Run, "instrument", instrument):
        try: return emulator_tests.main(argv, root)
        except processes.Interrupted: return None


class EmulatorRecords(lane_record_contract.ProducerContract, unittest.TestCase):
    def produce(self, scenario, results, say):
        with tempfile.TemporaryDirectory() as root, contextlib.redirect_stdout(StringIO()) as said:
            emulator_run(Path(root).resolve(), scenario)
        say(*said.getvalue().splitlines())

    def ran(self, scenario, **options):
        """(status, what it printed, what its records and log give, its kept files)."""
        with tempfile.TemporaryDirectory() as temporary:
            results = Path(temporary).resolve() / "results"
            with contextlib.redirect_stdout(StringIO()) as said, \
                    patch.dict(os.environ, {RESULTS_VARIABLE: str(results), lane_record.RUN_VARIABLE: "now"}):
                status = emulator_run(results.parent, scenario, **options)
            measured = lane_record.measure(said.getvalue(), results)
            kept = {path.stem: json.loads(path.read_text())
                    for path in results.glob(f"{emulator_tests.KEPT}/*.json")}
        return status, said.getvalue(), measured, kept

    def scenario(self, name):
        return next(found for found in lane_record_contract.SCENARIOS if found.name == name)

    def test_a_crash_or_a_timeout_leaves_the_record_incomplete_and_keeps_its_diagnostic(self):
        for options, why in (({"crashed": ("one",)}, "Process crashed."),
                             ({"timed_out": ("one",)}, f"the tests exceeded {emulator_tests.TEST_TIMEOUT}s")):
            with self.subTest(why=why):
                status, _, measured, kept = self.ran(self.scenario("passing"), **options)
                self.assertEqual(status, lane_results.UNMEASURED)
                self.assertEqual([(found["complete"], found["incompleteBecause"], found["counts"]["passed"])
                                  for found in measured.records], [(False, why, 2)])
                self.assertEqual(kept["one"]["crashed"], "Process crashed." if "crashed" in options else None)
                self.assertEqual(list(kept["one"]), ["run", "keptBy", "status", "seconds", "crashed", "tests"])

    def test_a_release_that_is_not_confirmed_changes_no_outcome(self):
        status, _, measured, _ = self.ran(self.scenario("cleanup failed"))
        self.assertEqual((status, measured.counted, measured.gaps), (0, (2, 0), []))

    def sharded(self, listed, *options):
        """(status, what it printed, its records, what its log counts) of two shards over the classes listed, or over
        the listing adb gives when listed is None. The instrumentation is a stand-in whose one test passes."""
        def instrument(run, kind, serial, package, instrumentation_runner, *, tests=(), log, extra=None, idle=()):
            return run_of("passed"), 0

        listing = contextlib.nullcontext() if listed is None else \
            patch.object(emulator_tests.Run, "listed", return_value=listed)
        with listing, \
                patch.object(emulator_tests.Run, "instrument", instrument), \
                tempfile.TemporaryDirectory() as temporary:
            results = Path(temporary).resolve() / "results"
            class Pool:
                def __init__(self, *arguments, **options): pass
                def take(self, *arguments, **options): return SimpleNamespace(key="member", serial="emulator-1")
                def release(self, *arguments, **options): return True
            with contextlib.redirect_stdout(StringIO()) as said, \
                    patch.dict(os.environ, {RESULTS_VARIABLE: str(results)}), \
                    patch.object(emulator_tests.emulator_pool, "Pool", Pool), \
                    patch.object(emulator_tests.Run, "build", return_value=("app.apk", "tests.apk")), \
                    patch.object(emulator_tests.Run, "prepare", return_value=("package", "runner")):
                status = emulator_tests.main(["--pool", "Example", "--owner", "Test", "--shards", "2",
                                              "--logs", temporary, *options], Path(temporary))
            measured = lane_record.measure(said.getvalue(), results)
            return status, said.getvalue(), lane_record.read(results).records, measured.counted

    def test_a_run_whose_map_left_every_class_out_says_so_and_counts_nothing(self):
        status, said, records, counted = self.sharded([], "--skip-class", "a.B", "--skip-class", "a.C")
        self.assertEqual((status, records, counted), (0, [], None))
        for shard in (1, 2):
            self.assertIn(f"PASS pixel_8-{shard}: no test ran: with the 2 classes left out by --skip-class, as the "
                          "merge queue does from the lane's function map (testMap), no test class was left", said)

    def test_a_run_with_no_class_and_none_left_out_does_not_blame_the_map(self):
        status, said, records, counted = self.sharded([])
        self.assertEqual((status, records, counted), (0, [], None))
        self.assertIn("no test ran: the runner listed no test class", said)
        self.assertNotIn("--skip-class", said)

    def test_only_a_shard_with_no_class_leaves_no_record_beside_one_that_ran(self):
        status, said, records, counted = self.sharded(["a.B"], "--skip-class", "a.C")
        self.assertEqual((status, len(records), counted), (0, 1, (1, 0)))
        self.assertIn("PASS pixel_8-2: its share of the classes is empty", said)
        self.assertNotIn("no test ran", said)

    def test_a_listing_that_failed_or_stopped_partway_is_unmeasured(self):
        partial = "INSTRUMENTATION_STATUS: class=a.B\nINSTRUMENTATION_STATUS: test=t\nINSTRUMENTATION_STATUS_CODE: 1\n" \
                  "INSTRUMENTATION_STATUS: class=a.B\nINSTRUMENTATION_STATUS: test=t\nINSTRUMENTATION_STATUS_CODE: 0\n"
        for answer in (emulator_tests.adb.Failed("shell am instrument exited 1: device offline"),
                       [SimpleNamespace(stdout="INSTRUMENTATION_FAILED: Process crashed.\n")],
                       [SimpleNamespace(stdout=partial)]):
            with self.subTest(answer=answer), patch.object(emulator_tests.adb, "run", side_effect=answer) as asked:
                status, said, _, counted = self.sharded(None, "--skip-class", "a.C")
                self.assertEqual((status, counted), (lane_results.UNMEASURED, (0, 0)))
                self.assertIn(f"UNMEASURED pixel_8-2: {emulator_tests.UNLISTED}", said)
                self.assertNotIn("PASS", said)
                asked.assert_called_once()

    def test_without_the_record_api_the_run_is_read_from_its_log(self):
        with patch.object(mobile_results, "lane_record", None):
            status, said, measured, kept = self.ran(self.scenario("two parts"))
        self.assertEqual((status, measured.records, measured.counted), (1, [], (4, 0)))
        self.assertEqual(sorted(kept), ["one", "two"])

    def test_new_wording_changes_no_count_or_verdict_of_a_record(self):
        def outcomes():
            status, said, measured, _ = self.ran(self.scenario("two parts"))
            return (status, measured.counted, measured.totals,
                    [failure for found in measured.records for failure in found["failures"]],
                    measured.unmeasured), said
        before, _ = outcomes()
        with patch.object(runner, "outcome", lambda status: "GOOD" if status == 0 else "BAD"):
            after, reworded = outcomes()
        self.assertEqual(before, after)
        self.assertIn("BAD two:", reworded)

    def test_another_runners_counts_in_the_same_log_are_counted_once_beside_the_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            results = Path(temporary).resolve() / "results"
            with contextlib.redirect_stdout(StringIO()) as said, \
                    patch.dict(os.environ, {RESULTS_VARIABLE: str(results)}):
                emulator_run(results.parent, self.scenario("passing"))
            self.assertEqual(lane_record.measure(said.getvalue() + "Executed 5 tests\n", results).counted, (7, 0))

    def test_a_record_kept_before_lane_records_is_still_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / emulator_tests.KEPT
            folder.mkdir()
            (folder / "old.json").write_text(json.dumps({
                "run": "old", "keptBy": "qk android emulator-tests", "status": 0, "seconds": 3, "crashed": None,
                "tests": [{"test": "a.B#t", "outcome": "passed", "seconds": 1.0}]}))
            lines = []
            emulator_tests.report(temporary, lines.append)
        self.assertEqual(lines[1:], ["old: passed 1.000s a.B#t",
                                     "old: 1 passed, 0 failed, 0 skipped, 0 unmeasured (adb exit status 0)"])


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

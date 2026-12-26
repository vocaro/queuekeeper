from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch
SOURCE = Path(__file__).resolve().parents[2] / "src/python"
sys.path.insert(0, str(SOURCE))
from queuekeeper import cli, lane_results
from queuekeeper_apple import xctest_shards
import host_isolation

# Stand-ins for swift and xcrun that answer as the toolchain does (Swift 6.4, Xcode 27.2), so these
# tests build nothing. tests/apple/fixtures/XCTestShards is the real toolchain's positive control.
TESTS = ["Alpha.DoublingTests/testTwo", "Alpha.DoublingTests/testThree", "Alpha.SkippingTests/testSkips",
         "Beta.FailingTests/testFailsOnRequest", "Beta.ZeroTests/testZero"]
SWIFT_TESTING = ["Alpha.doublingInSwiftTesting()"]
MORE_SWIFT_TESTING = ["Alpha.doublingInSwiftTesting()", "Alpha.TripleSuite/a()", "Alpha.TripleSuite/b()",
                      "Alpha.OtherSuite/c()"]
SWIFT = textwrap.dedent("""
    import json, os, pathlib, sys
    here = pathlib.Path(os.environ["FAKE_ROOT"])
    arguments = sys.argv[1:]
    with open(here / "calls.jsonl", "a") as calls: calls.write(json.dumps(["swift", *arguments, pathlib.Path.cwd().name]) + "\\n")
    if arguments[:2] == ["build", "--show-bin-path"]: print(here / "bin")
    elif arguments[:1] == ["build"]: sys.exit(int(os.environ.get("FAKE_BUILD_STATUS", "0")))
    elif arguments[:2] == ["test", "list"]:
        tests = json.loads(os.environ["FAKE_TESTS"])
        if isinstance(tests, dict): tests = tests[pathlib.Path.cwd().name]
        if "--disable-swift-testing" not in arguments: tests += json.loads(os.environ["FAKE_SWIFT_TESTING"])
        print("\\n".join(tests))
    elif arguments[:1] == ["test"]:
        import re
        filters = [argument.split("=", 1)[1] for argument in arguments if argument.startswith("--filter=")]
        skips = [argument.split("=", 1)[1] for argument in arguments if argument.startswith("--skip=")]
        with open(here / "profiles.jsonl", "a") as profiles: profiles.write(json.dumps(["swift test", os.environ.get("LLVM_PROFILE_FILE")]) + "\\n")
        # Swift Testing matches a filter against an id that goes on past the listed one, as its source location.
        chosen = [test for test in json.loads(os.environ["FAKE_SWIFT_TESTING"])
                  if (not filters or any(re.search(pattern, test + "/x.swift:1:2") for pattern in filters))
                  and not any(re.search(pattern, test + "/x.swift:1:2") for pattern in skips)]
        chosen = chosen[:len(chosen) - int(os.environ.get("FAKE_SWIFT_TESTING_DROP", "0"))]
        suites = sorted({test.split("/")[0].split(".", 1)[1] for test in chosen if "/" in test})
        if "--event-stream-output-path" in arguments:
            # Swift Testing's event stream, version 0: the test records, then each event as it happens.
            import time
            stream = open(arguments[arguments.index("--event-stream-output-path") + 1], "w")
            def record(what, **payload):
                stream.write(json.dumps({"version": 0, "kind": what, "payload": payload}) + "\\n")
                stream.flush()
            # An instant's two clocks from one reading, so that a process paused between two reads, as on a
            # loaded Mac, cannot set them apart (vocaro/queuekeeper#94).
            since1970 = time.time() - time.monotonic()
            def event(kind, test, **more):
                now = time.monotonic()
                record("event", **{"kind": kind, "testID": test + "/x.swift:1:2", "messages": [],
                                   "instant": {"absolute": now, "since1970": since1970 + now}, **more})
                if kind == "testEnded":
                    with open(here / "ended.jsonl", "a") as ended: ended.write(json.dumps(test) + "\\n")
            for suite in sorted({test.split("/")[0] for test in chosen if "/" in test}):
                record("test", kind="suite", id=suite + "/x.swift:1:2", name=suite)
            for test in chosen: record("test", kind="function", id=test + "/x.swift:1:2", name=test.split("/")[-1].split(".")[-1])
            delayed = os.environ.get("FAKE_EVENTS_DELAY")
            if delayed and any(re.search(delayed, test) for test in chosen):
                # Not a fixed sleep alone, which a slow start of the other processes, queued behind the xctest
                # shards on a loaded Mac, could outlast: first every other process's tests end, then 1.5 s more
                # (vocaro/queuekeeper#94).
                others = {test for test in json.loads(os.environ["FAKE_SWIFT_TESTING"]) if test not in chosen}
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    try: ended = {json.loads(line) for line in (here / "ended.jsonl").read_text().splitlines()}
                    except OSError: ended = set()
                    if others <= ended: break
                    time.sleep(0.02)
                time.sleep(1.5)
            for test in chosen:
                if "/" in test: event("testStarted", test.split("/")[0])
                event("testStarted", test)
                if os.environ.get("FAKE_EVENTS_HANG") and re.search(os.environ["FAKE_EVENTS_HANG"], test): time.sleep(60)
                time.sleep(0.05)
                if os.environ.get("FAKE_EVENTS_FAIL") and re.search(os.environ["FAKE_EVENTS_FAIL"], test):
                    event("issueRecorded", test, issue={"isKnown": False})
                if os.environ.get("FAKE_CANCEL_CASE") and re.search(os.environ["FAKE_CANCEL_CASE"], test):
                    # Its second of two cases cancels itself, which the console prints as passed (vocaro/queuekeeper#312).
                    for number in (1, 2):
                        event("testCaseStarted", test, _testCase={"displayName": str(number), "id": f"case {number}"},
                              messages=[{"symbol": "default",
                                         "text": f"Test case passing 1 argument n → {number} to x started."}])
                    event("testCaseCancelled", test, _testCase={"displayName": "2", "id": "case 2"},
                          _comments=[os.environ.get("FAKE_CANCEL_REASON", "a planted skip")])
                event("testEnded", test)
                if "/" in test: event("testEnded", test.split("/")[0])
        lost = os.environ.get("FAKE_LOST_LINES")
        if lost:
            # What SwiftPM through 6.4 does when a read splits a mark: the stream has the lines, the console not.
            for test in chosen:
                name = test.split("/")[-1].split(".")[-1]
                if re.search(lost, test):
                    event("testEnded", test, messages=[{"symbol": "skip",
                          "text": f'Test {name} was cancelled after 0.001 seconds: "Unmeasured: planted"'}])
                else: print(f"✔ Test {name} passed after 0.001 seconds.")
            record("event", kind="runEnded", messages=[{"symbol": "pass",
                   "text": f"Test run with {len(chosen)} tests in {len(suites)} suites passed after 0.001 seconds."}])
            sys.exit(0)
        for test in chosen: print(f"✔ Test {test.split('/')[-1].split('.')[-1]} passed after 0.001 seconds.")
        for suite in suites: print(f"✔ Suite {suite} passed after 2.500 seconds.")
        print(f"✔ Test run with {len(chosen)} test{'s' if len(chosen) != 1 else ''} in {len(suites)} suites passed "
              "after 0.001 seconds.")
""")
XCRUN = textwrap.dedent("""
    import json, os, pathlib, sys
    here = pathlib.Path(os.environ["FAKE_ROOT"])
    _, _, _, selectors, bundle = sys.argv
    with open(here / "calls.jsonl", "a") as calls: calls.write(json.dumps(["xcrun", selectors, bundle]) + "\\n")
    with open(here / "profiles.jsonl", "a") as profiles: profiles.write(json.dumps([selectors, os.environ.get("LLVM_PROFILE_FILE")]) + "\\n")
    module = pathlib.Path(bundle).stem
    every = json.loads(os.environ["FAKE_TESTS"])
    every = [test for tests in every.values() for test in tests] if isinstance(every, dict) else every
    tests = [test for test in every if test.startswith(module + ".")
             and any(test == s or test.split("/")[0] == s for s in selectors.split(","))]
    tests = tests[:len(tests) - int(os.environ.get("FAKE_DROP", "0"))]
    if os.environ.get("FAKE_HANG") == module: __import__("time").sleep(60)
    failed = skipped = 0
    print("Test Suite 'Selected tests' started at 2026-10-31 09:20:16.490.")
    for test in tests:
        name = "-[" + test.replace("/", " ") + "]"
        if "Skip" in test:
            skipped += 1
            reason = "Unmeasured: the 80 s backstop passed" if os.environ.get("FAKE_UNMEASURED") else "planted"
            print(f"x.swift:1: {name} : Test skipped - {reason}")
            print(f"Test Case '{name}' skipped (0.001 seconds).")
        elif "Fail" in test and os.environ.get("FAKE_FAIL"):
            failed += 1
            print(f"x.swift:1: error: {name} : planted failure")
            print(f"Test Case '{name}' failed (0.250 seconds).")
        else: print(f"Test Case '{name}' passed (1.500 seconds).")
    skips = f"{skipped} test{'s' if skipped != 1 else ''} skipped and " if skipped else ""
    print(f"Test Suite 'Selected tests' {'failed' if failed else 'passed'} at 2026-10-31 09:20:16.493.")
    print(f"\\t Executed {len(tests)} test{'s' if len(tests) != 1 else ''}, with {skips}{failed} failures (0 unexpected) in 0.1 (0.1) seconds")
    sys.exit(1 if failed else 0)
""")


class ShardPackingTests(unittest.TestCase):
    def test_longest_classes_go_first_into_the_least_loaded_shard(self):
        selected = [f"M.C{n}/test" for n in range(5)]
        seconds = {"M.C0": 10, "M.C1": 8, "M.C2": 5, "M.C3": 4, "M.C4": 1}
        packed, _ = xctest_shards.shards(selected, seconds, 2)
        # 10 and 8 apart; 5 beside the 8, 4 beside the 10, 1 beside the 13.
        self.assertEqual(packed, [(14, ["M.C0", "M.C3"]), (14, ["M.C1", "M.C2", "M.C4"])])

    def test_a_class_with_no_time_counts_the_median(self):
        selected = ["M.Known1/a", "M.Known2/a", "M.Known3/a", "M.New/a"]
        packed, _ = xctest_shards.shards(selected, {"M.Known1": 1, "M.Known2": 3, "M.Known3": 9}, 4)
        self.assertEqual([names for _, names in packed], [["M.Known3"], ["M.Known2"], ["M.New"], ["M.Known1"]])

    def test_no_more_shards_than_classes_and_every_test_kept(self):
        selected = ["M.A/one", "M.A/two", "M.B/one"]
        packed, classes = xctest_shards.shards(selected, {}, 12)
        self.assertEqual(len(packed), 2)
        self.assertEqual(classes, {"M.A": ["M.A/one", "M.A/two"], "M.B": ["M.B/one"]})

    def test_class_seconds_sum_every_outcome(self):
        log = ("Test Case '-[M.A one]' passed (1.250 seconds).\n"
               "Test Case '-[M.A two]' failed (0.750 seconds).\n"
               "Test Case '-[M.B one]' skipped (0.001 seconds).\n"
               "Test Case '-[M.B one]' started.\n")
        self.assertEqual(xctest_shards.class_seconds(log), {"M.A": 2.0, "M.B": 0.001})


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root))
        tools = self.root / "tools"
        tools.mkdir()
        for name, body in (("swift", SWIFT), ("xcrun", XCRUN)):
            path = tools / name
            path.write_text(f"#!{sys.executable}\n{body}")
            host_isolation.executable(path)
        for module in ("Alpha", "Beta", "Gamma"): (self.root / "bin" / f"{module}.xctest").mkdir(parents=True)
        self.package = self.root / "package"
        self.package.mkdir()
        # Not the results/ of a lane these tests run in, which would keep the stand-ins' test times.
        patcher = patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(xctest_shards.parallel.RESULTS_VARIABLE, None)
        self.environment = {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "FAKE_ROOT": str(self.root),
                            "FAKE_TESTS": json.dumps(TESTS), "FAKE_SWIFT_TESTING": json.dumps(SWIFT_TESTING)}

    def run_eng(self, *arguments, **environment):
        output = StringIO()
        with patch.dict(os.environ, {**self.environment, **environment}), redirect_stdout(output):
            status = cli.main(["apple", "xctest", "--unadmitted", "-C", str(self.package), *arguments])
        return status, output.getvalue()

    def calls(self):
        return [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]

    def test_every_class_runs_once_and_each_skip_counts_as_one(self):
        status, output = self.run_eng("-j", "2")
        self.assertEqual(status, 0, output)
        # As a lane counts the log: each process's totals once, the Swift Testing run's too.
        self.assertEqual(lane_results.counted(output), (6, 1))
        self.assertIn("queuekeeper xctest: 6 tests (1 skipped) in 5 processes, 2 at a time", output)
        xctest = [call for call in self.calls() if call[0] == "xcrun"]
        selectors = sorted(s for call in xctest for s in call[1].split(","))
        self.assertEqual(selectors, ["Alpha.DoublingTests", "Alpha.SkippingTests", "Beta.FailingTests", "Beta.ZeroTests"])
        # Each process loads only the bundle of its own classes' module.
        for _, chosen, bundle in xctest:
            self.assertTrue(all(s.startswith(Path(bundle).stem + ".") for s in chosen.split(",")), (chosen, bundle))
        self.assertEqual(self.calls()[0][:3], ["swift", "build", "--build-tests"])

    def test_options_reach_every_swift_command(self):
        status, output = self.run_eng("-c", "release", "--scratch-path", ".build/optimized",
                                      "--swift-option=-Xswiftc", "--swift-option=-warnings-as-errors", "--build-jobs", "2")
        self.assertEqual(status, 0, output)
        swift = [call for call in self.calls() if call[0] == "swift"]
        self.assertEqual({tuple(call[:2]) for call in swift},
                         {("swift", "build"), ("swift", "test")})
        for call in swift:
            # A test run's event stream, for its tests' start and finish times, goes after them.
            if "--event-stream-output-path" in call: call = call[:-5] + call[-1:]
            self.assertEqual(call[-7:-1], ["-c", "release", "--scratch-path", ".build/optimized", "-Xswiftc",
                                           "-warnings-as-errors"], call)
        self.assertIn("--jobs", self.calls()[0])
        self.assertTrue((self.package / xctest_shards.TIMINGS.format(configuration="release")).exists())

    def test_a_test_the_host_decided_leaves_the_run_unmeasured_not_passed(self):
        status, output = self.run_eng("--skip-build", FAKE_UNMEASURED="1")
        self.assertEqual(status, lane_results.UNMEASURED, output)
        self.assertIn("UNMEASURED: 1 tests the host decided", output)
        self.assertTrue(output.rstrip().endswith("Test skipped - Unmeasured: the 80 s backstop passed"), output)

    def test_a_failure_outranks_an_unmeasured_test(self):
        status, output = self.run_eng("--skip-build", FAKE_UNMEASURED="1", FAKE_FAIL="1")
        self.assertEqual(status, 1, output)

    def test_several_packages_build_in_turn_and_share_the_processes(self):
        second = self.root / "second"
        second.mkdir()
        tests = {"package": TESTS, "second": ["Gamma.LongTests/testLong", "Gamma.LongTests/testLonger"]}
        (second / xctest_shards.TIMINGS.format(configuration="debug")).parent.mkdir(parents=True)
        (second / xctest_shards.TIMINGS.format(configuration="debug")).write_text(json.dumps({"Gamma.LongTests": 500}))
        status, output = self.run_eng("-C", str(second), "-j", "1", FAKE_TESTS=json.dumps(tests))
        self.assertEqual(status, 0, output)
        # Five XCTest tests and two, and each package's one Swift Testing test.
        self.assertEqual(lane_results.counted(output), (9, 1))
        builds = [call[-1] for call in self.calls() if call[:3] == ["swift", "build", "--build-tests"]]
        self.assertEqual(builds, ["package", "second"])
        xctest = [call[1] for call in self.calls() if call[0] == "xcrun"]
        # The longest shard of either package runs first.
        self.assertEqual(xctest[0], "Gamma.LongTests")
        self.assertIn("== second: shard 1 of 1, Gamma", output)

    def test_a_skipped_class_is_left_out(self):
        status, output = self.run_eng("--skip-build", "--skip-class", "Alpha.DoublingTests", "--skip-class", "Alpha")
        self.assertEqual(status, 0, output)
        selectors = sorted(s for call in self.calls() if call[0] == "xcrun" for s in call[1].split(","))
        self.assertEqual(selectors, ["Alpha.SkippingTests", "Beta.FailingTests", "Beta.ZeroTests"])
        # Alpha alone names no unit: the Swift Testing test still ran.
        self.assertEqual(lane_results.counted(output), (4, 1))

    def test_a_skipped_swift_testing_suite_or_function_is_left_out(self):
        status, output = self.run_eng("--skip-build", "--skip-class", "Alpha.TripleSuite", "--skip-class",
                                      "Alpha.doublingInSwiftTesting()", FAKE_SWIFT_TESTING=json.dumps(MORE_SWIFT_TESTING))
        self.assertEqual(status, 0, output)
        run = [call for call in self.calls() if call[0] == "swift" and call[1] == "test" and "list" not in call[:3]]
        self.assertEqual(len(run), 1)
        # What it skips is named by its ids, a suite by its prefix and a function by its own.
        self.assertEqual(sorted(word for word in run[0] if word.startswith("--skip=")),
                         [r"--skip=^Alpha\.TripleSuite/", r"--skip=^Alpha\.doublingInSwiftTesting\(\)"])
        # The other suite's test ran, and each class: 5 of the XCTest classes' tests and its one.
        self.assertEqual(lane_results.counted(output), (6, 1))

    def test_a_recording_run_profiles_each_swift_testing_suite_and_function_in_a_process_of_its_own(self):
        folder = self.root / "recorded"
        status, output = self.run_eng("-j", "1", "--record-map", str(folder), FAKE_SWIFT_TESTING=json.dumps(MORE_SWIFT_TESTING))
        self.assertEqual(status, 0, output)
        manifest = json.loads((folder / xctest_shards.MANIFEST).read_text())["classes"]
        self.assertEqual(sorted(manifest), ["Alpha.DoublingTests", "Alpha.OtherSuite", "Alpha.SkippingTests", "Alpha.TripleSuite",
                                            "Alpha.doublingInSwiftTesting()", "Beta.FailingTests", "Beta.ZeroTests"])
        entry = manifest["Alpha.TripleSuite"]
        # The suite's own process, whose children each write a profile of their own; the binary that holds its code.
        self.assertEqual(entry["profile"], "Alpha.TripleSuite-%p.profraw")
        self.assertTrue(entry["binary"].endswith("Alpha.xctest/Contents/MacOS/Alpha"), entry)
        written = [json.loads(line) for line in (self.root / "profiles.jsonl").read_text().splitlines()]
        self.assertIn(["swift test", str(folder.resolve() / "Alpha.TripleSuite-%p.profraw")], written)
        # Each unit once, in a process that names only it, and none left to a shared one.
        runs = [call for call in self.calls() if call[0] == "swift" and call[1] == "test" and "list" not in call[:3]]
        self.assertEqual(len(runs), 3)
        self.assertTrue(all("--no-parallel" in run and sum(word.startswith("--filter=") for word in run) >= 1 for run in runs), runs)
        self.assertEqual(lane_results.counted(output)[0], 9)

    def test_a_recording_run_profiles_each_class_in_a_process_of_its_own(self):
        folder = self.root / "recorded"
        status, output = self.run_eng("-j", "1", "--record-map", str(folder))
        self.assertEqual(status, 0, output)
        calls = self.calls()
        # A profiled build in a build folder of its own, whose options every swift command takes.
        self.assertIn("-profile-generate", calls[0])
        self.assertIn(xctest_shards.RECORDING_SCRATCH, calls[0])
        xctest = [call[1] for call in calls if call[0] == "xcrun"]
        self.assertEqual(sorted(xctest), ["Alpha.DoublingTests", "Alpha.SkippingTests", "Beta.FailingTests", "Beta.ZeroTests"])
        manifest = json.loads((folder / xctest_shards.MANIFEST).read_text())
        # The Swift Testing function outside a suite is a unit too.
        self.assertEqual(sorted(manifest["classes"]), sorted([*xctest, "Alpha.doublingInSwiftTesting()"]))
        entry = manifest["classes"]["Beta.ZeroTests"]
        self.assertEqual(entry["profile"], "Beta.ZeroTests.profraw")
        self.assertTrue(entry["binary"].endswith("Beta.xctest/Contents/MacOS/Beta"), entry)
        # Each class's process wrote the profile its manifest names.
        written = [json.loads(line) for line in (self.root / "profiles.jsonl").read_text().splitlines()]
        self.assertIn(["Beta.ZeroTests", str(folder.resolve() / "Beta.ZeroTests.profraw")], written)

    def test_a_plain_run_is_not_profiled(self):
        status, output = self.run_eng("--skip-build")
        self.assertEqual(status, 0, output)
        self.assertFalse([call for call in self.calls() if "-profile-generate" in call])

    def test_a_failed_test_fails_the_run(self):
        status, output = self.run_eng("--skip-build", FAKE_FAIL="1")
        self.assertEqual(status, 1)
        self.assertIn("planted failure", output)
        self.assertRegex(output, r"queuekeeper xctest: .*FAILED: shard \d+ of \d+, Beta")

    def test_a_process_past_its_timeout_is_stopped_and_leaves_the_run_unmeasured(self):
        # Fixed: the 5 s limit is the behavior under test. A sibling shard that load held past it would be left
        # unmeasured too, which none of these assertions rules out, so it cannot fail the test.
        status, output = self.run_eng("--skip-build", "--timeout", "5", FAKE_HANG="Beta")
        self.assertEqual(status, lane_results.UNMEASURED, output)
        self.assertRegex(output, r"== shard \d+ of \d+, Beta .*: timed out after 5s")
        self.assertRegex(output, r"queuekeeper xctest: .*UNMEASURED: shard \d+ of \d+, Beta .*\(timed out after 5s\)")
        self.assertNotIn("FAILED", output)

    def test_a_process_that_runs_fewer_tests_than_it_was_given_fails(self):
        status, output = self.run_eng("--skip-build", "--filter", "Doubling", FAKE_DROP="1")
        self.assertEqual(status, 1)
        self.assertIn("(ran 1 of 2 tests)", output)

    def test_a_filter_names_single_tests_and_skips_swift_testing_it_does_not_match(self):
        status, output = self.run_eng("--skip-build", "--filter", "testTwo$")
        self.assertEqual(status, 0, output)
        self.assertEqual([call[1] for call in self.calls() if call[0] == "xcrun"], ["Alpha.DoublingTests/testTwo"])
        self.assertFalse([call for call in self.calls() if call[:2] == ["swift", "test"] and "list" not in call])
        self.assertEqual(lane_results.counted(output), (1, 0))

    def test_a_filter_that_matches_nothing_runs_nothing(self):
        status, output = self.run_eng("--skip-build", "--filter", "NoSuchTest")
        self.assertEqual(status, xctest_shards.parallel.NO_TESTS)
        self.assertFalse([call for call in self.calls() if call[0] == "xcrun"])

    def test_a_failed_build_runs_nothing(self):
        status, _ = self.run_eng(FAKE_BUILD_STATUS="65")
        self.assertEqual(status, 65)
        self.assertEqual([call[:2] for call in self.calls()], [["swift", "build"]])

    def test_the_last_run_orders_the_next(self):
        self.run_eng("--skip-build")
        timings = json.loads((self.package / xctest_shards.TIMINGS.format(configuration="debug")).read_text())
        self.assertEqual(timings["Alpha.DoublingTests"], 3.0)
        (self.package / xctest_shards.TIMINGS.format(configuration="debug")).write_text(json.dumps(
            {"Alpha.DoublingTests": 1, "Alpha.SkippingTests": 1, "Beta.FailingTests": 1, "Beta.ZeroTests": 99}))
        (self.root / "calls.jsonl").unlink()
        self.run_eng("--skip-build", "-j", "1")
        self.assertEqual([call[1] for call in self.calls() if call[0] == "xcrun"][0], "Beta.ZeroTests")


class SplitSwiftTestingTests(unittest.TestCase):
    """--split-swift-testing: Swift Testing suites packed into the shards beside the XCTest classes, each
    shard's suites in a swift test process of their own that runs one test at a time."""
    SUITES = ["Alpha.SuiteA/one()", "Alpha.SuiteA/two()", "Alpha.SuiteB/three()", "Alpha.doublingInSwiftTesting()"]

    # The same stand-in toolchain as RunnerTests', without running its tests again.
    run_eng, calls = RunnerTests.run_eng, RunnerTests.calls

    def setUp(self):
        RunnerTests.setUp(self)
        self.environment["FAKE_SWIFT_TESTING"] = json.dumps(self.SUITES)

    def swift_testing_runs(self):
        return [call for call in self.calls() if call[:2] == ["swift", "test"] and call[2] != "list"]

    def selected(self):
        import re
        runs = self.swift_testing_runs()
        filters = [[argument.split("=", 1)[1] for argument in call if argument.startswith("--filter=")] for call in runs]
        return sorted(test for patterns in filters for test in self.SUITES
                      if any(re.search(pattern, test) for pattern in patterns))

    def test_each_shard_runs_its_suites_one_test_at_a_time_and_every_test_once(self):
        status, output = self.run_eng("--skip-build", "-j", "2", "--split-swift-testing")
        self.assertEqual(status, 0, output)
        runs = self.swift_testing_runs()
        self.assertGreater(len(runs), 1, "the suites are split over several processes")
        for call in runs:
            self.assertIn("--no-parallel", call)
            self.assertIn("--disable-xctest", call)
            # Shards of one package run at once only past SwiftPM's lock on its .build.
            self.assertIn("--ignore-lock", call)
        # A suite goes whole into one process, and every Swift Testing test runs exactly once.
        self.assertEqual(self.selected(), sorted(self.SUITES))
        self.assertIn("--filter=^Alpha\\.SuiteA/", [argument for call in runs for argument in call])
        self.assertEqual(lane_results.counted(output), (9, 1))
        self.assertRegex(output, r"== shard \d+ of \d+, Swift Testing \(about \d+s\): PASS")

    def test_without_the_option_swift_testing_runs_once_concurrently(self):
        status, output = self.run_eng("--skip-build", "-j", "2")
        self.assertEqual(status, 0, output)
        runs = self.swift_testing_runs()
        self.assertEqual(len(runs), 1)
        self.assertNotIn("--no-parallel", runs[0])
        self.assertNotIn("--ignore-lock", runs[0])
        self.assertFalse([argument for argument in runs[0] if argument.startswith("--filter")])
        self.assertEqual(lane_results.counted(output), (9, 1))

    def test_a_filter_selects_single_tests_of_a_suite(self):
        status, output = self.run_eng("--skip-build", "--split-swift-testing", "--filter", "SuiteA/one")
        self.assertEqual(status, 0, output)
        self.assertEqual(self.selected(), ["Alpha.SuiteA/one()"])
        self.assertFalse([call for call in self.calls() if call[0] == "xcrun"])
        self.assertEqual(lane_results.counted(output), (1, 0))

    def test_a_process_that_runs_fewer_swift_testing_tests_than_it_was_given_fails(self):
        status, output = self.run_eng("--skip-build", "--split-swift-testing", "--filter", "SuiteA",
                                      FAKE_SWIFT_TESTING_DROP="1")
        self.assertEqual(status, 1, output)
        self.assertIn("(ran 1 of 2 tests)", output)

    def test_a_suites_last_time_orders_the_next_run(self):
        timings = self.package / xctest_shards.TIMINGS.format(configuration="debug")
        self.run_eng("--skip-build", "--split-swift-testing")
        self.assertEqual(json.loads(timings.read_text())["Alpha.SuiteA"], 2.5)
        timings.write_text(json.dumps({"Alpha.SuiteB": 99}))
        (self.root / "calls.jsonl").unlink()
        self.run_eng("--skip-build", "-j", "1", "--split-swift-testing")
        first = self.swift_testing_runs()[0]
        self.assertIn("--filter=^Alpha\\.SuiteB/", first)
        self.assertNotIn("--filter=^Alpha\\.SuiteA/", first)

    def test_suite_seconds_reads_only_the_units_a_process_ran(self):
        log = ("✔ Suite SuiteA passed after 2.500 seconds.\n✘ Suite SuiteB failed after 1.250 seconds with 1 issue.\n"
               "✔ Suite Inner passed after 9.000 seconds.\n✔ Suite \"Shown name\" passed after 3.000 seconds.\n")
        self.assertEqual(xctest_shards.suite_seconds(log, ["M.SuiteA", "M.SuiteB"]), {"M.SuiteA": 2.5, "M.SuiteB": 1.25})


class SwiftTestingTimesTests(unittest.TestCase):
    """Each Swift Testing test's wall-clock start and finish, from its process's event stream, kept with its
    id, shard, verdict and seconds."""
    run_eng, calls = RunnerTests.run_eng, RunnerTests.calls
    setUp = SplitSwiftTestingTests.setUp
    SUITES = SplitSwiftTestingTests.SUITES

    def kept(self, results=None):
        path = (Path(results) / xctest_shards.TEST_TIMES if results
                else self.package / xctest_shards.LOCAL_TEST_TIMES.format(configuration="debug"))
        return json.loads(path.read_text())["tests"]

    def test_shards_run_in_another_order_than_printed_keep_each_tests_own_times(self):
        # SuiteA's shard is printed before the others' and starts its tests 1.5 s after theirs have ended.
        status, output = self.run_eng("--skip-build", "-j", "3", "--split-swift-testing", FAKE_EVENTS_DELAY="SuiteA")
        self.assertEqual(status, 0, output)
        printed = [line for line in output.splitlines() if line.startswith("== ") and "Swift Testing" in line]
        self.assertIn("about", printed[0])
        tests = self.kept()
        self.assertEqual(sorted(entry["test"] for entry in tests), sorted(self.SUITES))
        shard_of = {entry["test"]: entry["shard"] for entry in tests}
        first_printed = printed[0][3:printed[0].index(": ")]
        self.assertEqual({shard_of["Alpha.SuiteA/one()"], shard_of["Alpha.SuiteA/two()"]}, {first_printed})
        self.assertNotEqual(shard_of["Alpha.SuiteB/three()"], first_printed)
        # Kept in the order they started, not the order their output was printed.
        self.assertEqual([entry["test"] for entry in tests][-2:], ["Alpha.SuiteA/one()", "Alpha.SuiteA/two()"])
        started = {entry["test"]: datetime.fromisoformat(entry["started"]) for entry in tests}
        self.assertGreater(started["Alpha.SuiteA/one()"] - started["Alpha.SuiteB/three()"], timedelta(seconds=1))
        for entry in tests:
            self.assertEqual(entry["verdict"], "passed")
            finished = datetime.fromisoformat(entry["finished"])
            self.assertIsNotNone(finished.utcoffset())
            self.assertGreaterEqual(entry["seconds"], 0.05)
            self.assertAlmostEqual((finished - started[entry["test"]]).total_seconds(), entry["seconds"], delta=0.01)
        self.assertRegex(output, r"queuekeeper xctest: 4 Swift Testing tests' start and finish times in .*swift-testing-times")

    def test_a_test_whose_process_times_out_keeps_its_start(self):
        status, output = self.run_eng("--skip-build", "--split-swift-testing", "--filter", "SuiteB", "--timeout", "5",
                                      FAKE_EVENTS_HANG="three")
        self.assertEqual(status, lane_results.UNMEASURED, output)
        [entry] = self.kept()
        self.assertEqual(entry["test"], "Alpha.SuiteB/three()")
        self.assertEqual(entry["verdict"], "unmeasured")
        self.assertEqual(entry["reason"], "timed out")
        self.assertIsNotNone(entry["started"])
        self.assertIsNone(entry["finished"])
        self.assertIsNone(entry["seconds"])

    def test_a_lanes_results_keep_them_and_a_second_run_writes_beside_the_first(self):
        results = self.root / "results"
        for _ in range(2):
            status, output = self.run_eng("--skip-build", "--filter", "SuiteA", FAKE_EVENTS_FAIL="two",
                                          QUEUEKEEPER_RESULTS_DIR=str(results))
        self.assertEqual({entry["test"]: entry["verdict"] for entry in self.kept(results)},
                         {"Alpha.SuiteA/one()": "passed", "Alpha.SuiteA/two()": "failed"})
        self.assertTrue((results / "xctest/swift-testing-times-2.json").is_file())
        self.assertEqual({entry["shard"] for entry in self.kept(results)}, {"Swift Testing"})
        self.assertFalse((self.package / xctest_shards.LOCAL_TEST_TIMES.format(configuration="debug")).exists())

    def test_xctest_alone_keeps_no_times(self):
        self.environment["FAKE_SWIFT_TESTING"] = "[]"
        status, output = self.run_eng("--skip-build")
        self.assertEqual(status, 0, output)
        self.assertNotIn("start and finish times", output)
        self.assertFalse((self.package / xctest_shards.LOCAL_TEST_TIMES.format(configuration="debug")).exists())


class CanceledCaseTests(unittest.TestCase):
    """A case of a parameterized test that canceled itself, which Swift Testing prints as passed and only its event
    stream records (vocaro/queuekeeper#312), counts its test as skipped, or as unmeasured for an Unmeasured: reason."""
    FIXTURE = Path(__file__).resolve().parent / "fixtures/SwiftTestingCases"
    run_eng, calls = RunnerTests.run_eng, RunnerTests.calls
    setUp = SplitSwiftTestingTests.setUp
    SUITES = SplitSwiftTestingTests.SUITES

    def test_the_console_alone_counts_every_case_passed(self):
        # The control: what a lane read before, every test executed and none skipped.
        self.assertEqual(lane_results.counted((self.FIXTURE / "console.log").read_text()), (3, 0))

    def test_the_captured_stream_counts_each_test_with_a_canceled_case_once_and_names_each_case(self):
        console = (self.FIXTURE / "console.log").read_text()
        lines = xctest_shards.canceled_cases((self.FIXTURE / "events.jsonl").read_text())
        self.assertEqual(sorted(line for line in lines if not line.startswith(" ")), [
            '➜ Test cases(n:) was cancelled after 0.001 seconds in 1 of its 4 test cases: '
            '"Unmeasured: the planted wait"',
            '➜ Test skipping(n:) was cancelled after 0.001 seconds in 1 of its 2 test cases: "a planted skip"'])
        self.assertIn('    ➜ Test case passing 1 argument n → 1 to cases(n:) was cancelled: '
                      '"Unmeasured: the planted wait"', lines)
        self.assertIn('    ➜ Test case passing 1 argument n → 2 to skipping(n:) was cancelled: '
                      '"a planted skip"', lines)
        log = console + "\n".join(lines) + "\n"
        # Three tests, two of them skipped: fine() alone executed whole.
        self.assertEqual(lane_results.counted(log), (3, 2))
        self.assertEqual(lane_results.executed_tests(log), 1)
        [unmeasured] = lane_results.unmeasured_tests(log)
        self.assertIn("cases(n:)", unmeasured)
        self.assertEqual(len(lane_results.canceled_tests(log)), 2)
        found = {entry["test"]: entry["verdict"] for entry in
                 xctest_shards.test_times((self.FIXTURE / "events.jsonl").read_text(), "Swift Testing")}
        self.assertEqual(found, {"CasesTests.cases(n:)": "canceled", "CasesTests.skipping(n:)": "canceled",
                                 "CasesTests.fine()": "passed"})

    def test_a_test_that_canceled_itself_whole_or_failed_gets_no_second_line(self):
        def event(kind, **more):
            return json.dumps({"version": 0, "kind": "event",
                               "payload": {"kind": kind, "testID": "M.t(n:)/T.swift:1:2", "messages": [],
                                           "instant": {"absolute": 1.0, "since1970": 2.0}, **more}})
        cancel = event("testCaseCancelled", _testCase={"displayName": "1", "id": "c1"}, _comments=["Unmeasured: x"])
        self.assertEqual(len(xctest_shards.canceled_cases(cancel)), 2)
        self.assertEqual(xctest_shards.canceled_cases("\n".join([cancel, event("testCancelled")])), [])
        self.assertEqual(xctest_shards.canceled_cases("\n".join([cancel, event("issueRecorded", issue={})])), [])
        # With no reason, no started case and no record, it still counts, named by its id.
        [line, case] = xctest_shards.canceled_cases(event("testCaseCancelled", _testCase={"displayName": "1"}))
        self.assertEqual(line, "➜ Test t(n:) was cancelled after an unknown time in 1 of its 1 test cases.")
        self.assertEqual(lane_results.counted("✔ Test run with 1 test passed after 0.1 seconds.\n" + line), (1, 1))

    def test_an_unmeasured_case_leaves_the_run_unmeasured(self):
        status, output = self.run_eng("--skip-build", "--split-swift-testing", "--filter", "SuiteB",
                                      FAKE_CANCEL_CASE="three", FAKE_CANCEL_REASON="Unmeasured: the planted wait")
        self.assertEqual(status, lane_results.UNMEASURED, output)
        self.assertEqual(lane_results.counted(output), (1, 1))
        self.assertIn("UNMEASURED: 1 tests the host decided", output)
        self.assertRegex(output, r"== shard 1 of 1, Swift Testing .*: PASS \(1 tests, 1 skipped, ")
        self.assertIn('➜ Test three() was cancelled after ', output)
        self.assertIn('    ➜ Test case passing 1 argument n → 2 to x was cancelled: "Unmeasured: the planted wait"',
                      output)

    def test_a_skipped_case_counts_its_test_skipped_and_the_run_passes(self):
        status, output = self.run_eng("--skip-build", "--filter", "SuiteA", FAKE_CANCEL_CASE="one")
        self.assertEqual(status, 0, output)
        self.assertEqual(lane_results.counted(output), (2, 1))
        self.assertIn("queuekeeper xctest: 2 tests (1 skipped)", output)
        self.assertEqual({entry["test"]: entry["verdict"] for entry in SwiftTestingTimesTests.kept(self)},
                         {"Alpha.SuiteA/one()": "canceled", "Alpha.SuiteA/two()": "passed"})


class ReasonOfSeveralLinesTests(unittest.TestCase):
    """Skips and cancellations whose reasons span lines, as a real swift test run printed them
    (vocaro/queuekeeper#674)."""
    FIXTURE = Path(__file__).resolve().parent / "fixtures/SwiftTestingReasons"
    run_eng, calls = RunnerTests.run_eng, RunnerTests.calls
    setUp = SplitSwiftTestingTests.setUp
    SUITES = SplitSwiftTestingTests.SUITES

    def captured(self): return [(self.FIXTURE / name).read_text() for name in ("console.log", "events.jsonl")]

    def test_the_captured_console_counts_each_once_and_reads_the_results_after_them(self):
        console, _ = self.captured()
        # Of eight tests one was canceled and three were skipped; the canceled case is in the stream alone.
        self.assertEqual(lane_results.counted(console), (8, 4))
        self.assertEqual(lane_results.unmeasured_tests(console), [
            '➜ Test cancels() was cancelled after 0.001 seconds: "Unmeasured: the host was busy',
            '➜ Test "a "shown" name" skipped: "Unmeasured: skipped by a trait'])

    def test_a_canceled_cases_reason_is_put_on_one_line(self):
        console, events = self.captured()
        [line, case] = xctest_shards.canceled_cases(events)
        self.assertRegex(line, r'^➜ Test cases\(n:\) was cancelled after \S+ seconds in 1 of its 2 test cases: '
                               r'"Unmeasured: one case second line"$')
        self.assertEqual(case, "    ➜ Test case passing 1 argument n → 2 to cases(n:) was cancelled: "
                               '"Unmeasured: one case second line"')
        log = f"{console}{line}\n{case}\n"
        self.assertEqual(lane_results.counted(log), (8, 5))
        self.assertEqual(len(lane_results.unmeasured_tests(log)), 3)

    def test_a_canceled_case_whose_reason_spans_lines_leaves_the_run_unmeasured(self):
        reason = "Unmeasured: the planted wait\n➜ Test ghost() skipped.\nsecond line"
        status, output = self.run_eng("--skip-build", "--split-swift-testing", "--filter", "SuiteB",
                                      FAKE_CANCEL_CASE="three", FAKE_CANCEL_REASON=reason)
        self.assertEqual(status, lane_results.UNMEASURED, output)
        self.assertEqual(lane_results.counted(output), (1, 1))
        self.assertIn("UNMEASURED: 1 tests the host decided", output)

    def test_a_line_lost_or_parted_by_other_output_is_put_back_only_when_its_first_is_missing(self):
        console, events = self.captured()
        self.assertEqual(xctest_shards.lost_lines(console, events), [])
        self.assertEqual(xctest_shards.lost_lines(console.replace("planned\n", "planned\nother output\n"), events), [])
        lost = '➜ Test skips() skipped: "planned\nsecond line"'
        self.assertEqual(xctest_shards.lost_lines(console.replace(lost + "\n", ""), events), [lost])


class LostLineTests(unittest.TestCase):
    """Lines that swift test dropped from its console output, put back from the event stream (vocaro/queuekeeper#643)."""
    run_eng, calls = RunnerTests.run_eng, RunnerTests.calls
    setUp = SplitSwiftTestingTests.setUp
    SUITES = SplitSwiftTestingTests.SUITES
    # What Swift 6.4.4 (testing library 2503) printed on 2026-12-24, and its stream's messages, for tests like these.
    RESULTS = [("testSkipped", "skip", "Suite B skipped: \"off\""),
               ("testSkipped", "skip", "Test b1() skipped: \"off\""),
               ("testSkipped", "skip", "Test \"a \"named\" skip\" skipped: \"named reason\""),
               ("testSkipped", "skip", "Test two() skipped: \"planned\nsecond line\""),
               ("testSkipped", "skip", "Test same() skipped."),
               ("testSkipped", "skip", "Test same() skipped."),
               ("testEnded", "skip", "Test stops() was cancelled after 0.001 seconds: \"Unmeasured: planted\""),
               ("testEnded", "pass", "Test fine() passed after 0.001 seconds."),
               ("testEnded", "passWithKnownIssue", "Test known() passed after 0.001 seconds with 1 known issue."),
               ("testEnded", "fail", "Test bad() failed after 0.001 seconds with 1 issue."),
               ("runEnded", "fail", "Test run with 9 tests in 2 suites failed after 1.002 seconds with 2 issues.")]
    EVENTS = "\n".join(json.dumps({"version": 0, "kind": "event", "payload": {
        "kind": kind, "messages": [{"symbol": symbol, "text": text}]}}) for kind, symbol, text in RESULTS)
    PRINTED = [f"{xctest_shards.MARKS[symbol]} {text}" for _, symbol, text in RESULTS]

    def lost(self, printed): return xctest_shards.lost_lines("\n".join(printed) + "\n", self.EVENTS)

    def test_a_whole_console_gets_no_line(self):
        self.assertEqual(self.lost(self.PRINTED), [])

    def test_each_lost_result_is_put_back_and_a_lost_pass_is_not(self):
        whole = lane_results.counted("\n".join(self.PRINTED))
        for number, line in enumerate(self.PRINTED):
            with self.subTest(line=line):
                rest = self.PRINTED[:number] + self.PRINTED[number + 1:]
                expected = [] if line.startswith(("✔", "━", "➜ Suite")) else [line]
                self.assertEqual(self.lost(rest), expected)
                self.assertEqual(lane_results.counted("\n".join(rest + expected)), whole)

    def test_a_verbose_consoles_longer_name_is_the_same_test(self):
        printed = [line.replace('skip" skipped', "skip\" (aka 'named()') skipped") for line in self.PRINTED]
        self.assertNotEqual(printed, self.PRINTED)
        self.assertEqual(self.lost(printed), [])

    def test_a_total_printed_after_a_tests_unended_line_is_not_repeated(self):
        self.assertEqual(self.lost([*self.PRINTED[:-1], "no newline" + self.PRINTED[-1]]), [])

    def test_the_captured_run_lost_nothing(self):
        fixture = CanceledCaseTests.FIXTURE
        self.assertEqual(xctest_shards.lost_lines((fixture / "console.log").read_text(),
                                                  (fixture / "events.jsonl").read_text()), [])

    def test_a_run_whose_unmeasured_line_and_total_were_lost_is_unmeasured_not_passed_or_failed(self):
        status, output = self.run_eng("--skip-build", "--filter", "SuiteA", FAKE_LOST_LINES="two")
        self.assertEqual(status, lane_results.UNMEASURED, output)
        self.assertEqual(lane_results.counted(output), (2, 1))
        self.assertIn("missing from swift test's output above", output)


class EventStreamTests(unittest.TestCase):
    """test_times over event streams written as Swift Testing writes them."""

    @staticmethod
    def stream(*records):
        return "\n".join(json.dumps({"version": 0, "kind": kind, "payload": payload}) for kind, payload in records)

    @staticmethod
    def event(kind, test, at, **more):
        return "event", {"kind": kind, "testID": test, "instant": {"absolute": at - 1000, "since1970": at}, **more}

    def test_verdicts_and_times_of_functions_not_suites(self):
        at = 1_794_000_000.0
        text = self.stream(
            ("test", {"kind": "suite", "id": "M.S/S.swift:3:2"}),
            ("test", {"kind": "function", "id": "M.S/ok()/S.swift:4:3"}),
            ("test", {"kind": "function", "id": "M.S/bad()/S.swift:5:3"}),
            ("test", {"kind": "function", "id": "M.S/known()/S.swift:6:3"}),
            ("test", {"kind": "function", "id": "M.S/off()/S.swift:7:3"}),
            self.event("runStarted", None, at),
            self.event("testStarted", "M.S/S.swift:3:2", at),
            self.event("testStarted", "M.S/ok()/S.swift:4:3", at + 0.5),
            self.event("testStarted", "M.S/bad()/S.swift:5:3", at + 0.25),
            self.event("issueRecorded", "M.S/bad()/S.swift:5:3", at + 0.3, issue={"isKnown": False}),
            self.event("testStarted", "M.S/known()/S.swift:6:3", at + 0.3),
            self.event("issueRecorded", "M.S/known()/S.swift:6:3", at + 0.35, issue={"isKnown": True}),
            self.event("issueRecorded", "M.S/ok()/S.swift:4:3", at + 0.6, issue={"isKnown": False, "severity": "warning"}),
            self.event("testEnded", "M.S/known()/S.swift:6:3", at + 0.4),
            self.event("testEnded", "M.S/bad()/S.swift:5:3", at + 1.0),
            self.event("testSkipped", "M.S/off()/S.swift:7:3", at + 1.0),
            self.event("testEnded", "M.S/ok()/S.swift:4:3", at + 2.0),
            self.event("testEnded", "M.S/S.swift:3:2", at + 2.0))
        found = {entry["test"]: entry for entry in xctest_shards.test_times(text, "shard 1 of 2, Swift Testing")}
        self.assertEqual(list(found), ["M.S/ok()", "M.S/bad()", "M.S/known()", "M.S/off()"])
        self.assertEqual({test: entry["verdict"] for test, entry in found.items()},
                         {"M.S/ok()": "passed", "M.S/bad()": "failed", "M.S/known()": "passed", "M.S/off()": "skipped"})
        self.assertEqual(found["M.S/bad()"]["seconds"], 0.75)
        self.assertEqual(datetime.fromisoformat(found["M.S/ok()"]["started"]).timestamp(), at + 0.5)
        self.assertEqual(datetime.fromisoformat(found["M.S/ok()"]["finished"]).timestamp(), at + 2.0)
        self.assertIsNone(found["M.S/off()"]["started"])
        self.assertEqual({entry["shard"] for entry in found.values()}, {"shard 1 of 2, Swift Testing"})

    def test_a_start_with_no_finish_and_a_line_cut_short_are_kept_as_far_as_they_go(self):
        at = 1_794_000_000.0
        text = self.stream(self.event("testStarted", "M.f()/F.swift:1:2", at),
                           self.event("testStarted", "M.S/S.swift:3:2", at)) + '\n{"version":0,"kind":"ev'
        # Without test records, a function is told from a suite by its parentheses.
        [entry] = xctest_shards.test_times(text, "Swift Testing", timed_out=True)
        self.assertEqual((entry["test"], entry["verdict"], entry["reason"], entry["finished"], entry["seconds"]),
                         ("M.f()", "unmeasured", "timed out", None, None))
        self.assertEqual(datetime.fromisoformat(entry["started"]).timestamp(), at)
        [entry] = xctest_shards.test_times(text, "Swift Testing")
        self.assertEqual(entry["reason"], "its process ended first")


if __name__ == "__main__":
    unittest.main()

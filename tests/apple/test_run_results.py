"""`qk apple results keep`: a passing run's per-test outcomes and seconds, for a lane that runs xcodebuild itself (#260)."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import cli, lane_record, lane_report, lane_results, parallel, plugins, processes, remote
from queuekeeper_apple import run_results
from queuekeeper_apple.simulators import matrix
from queuekeeper_mobile import results as mobile_results, runner
from test_support import lane_record_contract
import host_isolation

ENG = Path(__file__).resolve().parents[2] / "scripts/qk"
# xcresulttool, printing the summary.json and tests.json a fixture bundle holds; without them, a failure.
FAKE_XCRUN = r'''
import json, pathlib, sys
args = sys.argv[1:]
assert args[:3] == ["xcresulttool", "get", "test-results"], args
bundle = pathlib.Path(args[args.index("--path") + 1])
if args[3] == "activities":
    records = json.loads((bundle / "activities.json").read_text())
    test = args[args.index("--test-id") + 1]
    if test not in records: sys.exit("Error: no activities for the requested test")
    print(json.dumps(records[test]))
    sys.exit(0)
record = bundle / f"{args[3]}.json"
if not record.exists(): sys.exit(f"Error: {record.parent} is not a result bundle")
print(record.read_text())
'''
LOG = """Test Case '-[UI.Smoke testOpens]' started.
Test Case '-[UI.Smoke testOpens]' passed (1.250 seconds).
2026-11-07 16:16:45.147 xctest[1:2] noise that names no outcome
\t Executed 5 tests, with 2 tests skipped and 0 failures (0 unexpected) in 2.0 (2.0) seconds
"""


def case(name, result, seconds=None, *children):
    node = {"name": f"{name}()", "nodeIdentifier": f"Smoke/{name}()", "nodeType": "Test Case", "result": result,
            "children": list(children)}
    if seconds is not None: node["durationInSeconds"] = seconds
    return node


def skip(text):
    return {"name": text, "nodeType": "Skip Message"}


CASES = [case("testOpens", "Passed", 1.25), case("testBroken", "Failed", 0.5), case("testOptional", "Skipped", 0, skip("Test skipped - planted")),
         case("testKnown", "Expected Failure", 0.1), case("testBusy", "Skipped", 0, skip("/p/T.swift:5: Test skipped - Unmeasured: the host was busy")),
         case("testLost", "Passed"), case("testOdd", "Mystery", 0.2)]


def simulator_tests(root, scenario, *, shards=None, unreadable=(), stopped_by=None, crashed=(), unbooted=()):
    """Run `qk apple simulator-tests`' main() over stand-ins for the pool, the build, the boots and xcodebuild, which
    leaves each part of scenario the result bundle its tests give. Returns its status, or None for a stopped run.
    A part in unreadable ends with status 65, leaves no bundle and counts nothing in its log; one in crashed ends with
    status 65 and a bundle that names no failed test; a shard in unbooted does not boot."""
    bundles = {}

    class Pool:
        def __init__(self, *arguments, **options): self.taken = 0
        def take(self, *arguments, **options):
            self.taken += 1
            return SimpleNamespace(udid=f"UDID-{self.taken}", key=f"member {self.taken}", kept=False, reset=True,
                                   cloned=False, created=False, spotlight=None)
        def run(self, *arguments, **options): pass
        def release(self, lease, **options): return True

    def xcodebuild(command, *, cwd, log_path, **options):
        label = re.sub(r"-run\d+$", "", Path(log_path).stem)
        kind = label.rsplit("-", 1)[0] if shards else label
        tests = scenario.parts[kind]
        if shards: tests = [tests[int(label.rsplit("-", 1)[1]) - 1]]
        if kind in scenario.unfinished: raise stopped_by or processes.Interrupted(signal.SIGTERM, "stand-in")
        nodes, said = [], []
        for name, outcome in tests:
            suite, method = name.split("/")
            found = {"passed": "Passed", "failed": "Failed"}.get(outcome, "Skipped")
            node = {"nodeType": "Test Case", "name": f"{method}()", "nodeIdentifier": f"{name}()", "result": found,
                    "durationInSeconds": 1.0, "children": []}
            if outcome == "unmeasured":
                node["children"].append(skip("Test skipped - Unmeasured: the host was busy"))
            if outcome == "failed":
                node["children"].append({"nodeType": "Failure Message", "name": "XCTAssert failed",
                                         "sourceLocation": {"filePath": "/src/T.swift", "lineNumber": 7}})
            nodes.append(node)
            said.append(f"Test Case '-[{suite} {method}]' {found.lower()} (1.000 seconds).")
        failed = sum(outcome == "failed" for _, outcome in tests)
        skipped = sum(outcome in ("skipped", "unmeasured") for _, outcome in tests)
        Path(log_path).write_text("\n".join(said) + "\n")
        if kind in unreadable: return 65
        summary = {"totalTestCount": len(tests), "skippedTests": skipped, "failedTests": failed}
        bundles[command[command.index("-resultBundlePath") + 1]] = (
            summary, {"testNodes": [{"nodeType": "Test Suite", "name": "Suite", "children": nodes}]})
        if kind in scenario.cleanup: raise processes.Unconfirmed("stand-in left a process")
        return 65 if failed or kind in crashed else 0

    def boot(run, label, *arguments):
        if label not in unbooted: return True
        run.finish(label, lane_results.UNMEASURED, "the boot exceeded its limit, so no test ran")
        return False

    def listed(run, label, device, xctestrun):
        names = [name for name, _ in next(iter(scenario.parts.values()))]
        listing = run.listing_of(label)
        listing.shares = [[f"-only-testing:{name}"] for name in names]
        listing.found = names, set()
        return listing

    argv = ["--scheme", "App", "--runtime", "iOS-27-0", "--pool", "P", "--derived-data", str(root / "derived"),
            "--logs", str(root / "logs")]
    for kind in scenario.parts: argv += ["--device", kind]
    if scenario.repeats > 1: argv += ["--repeat", str(scenario.repeats)]
    if shards: argv += ["--shards", str(shards)]
    with patch.object(matrix.simulator_pool, "Pool", Pool), patch.object(matrix.processes, "run", xcodebuild), \
            patch.object(matrix, "bundle_record", lambda bundle: bundles.get(str(bundle))), \
            patch.object(matrix.Run, "boot", boot), \
            patch.object(matrix.Run, "listed", listed), \
            patch.object(matrix.Run, "build", lambda *arguments: root / "App.xctestrun"):
        try: return matrix.main(argv, root)
        except processes.Interrupted: return None


class SimulatorRecords(lane_record_contract.ProducerContract, unittest.TestCase):
    def produce(self, scenario, results, say):
        with tempfile.TemporaryDirectory() as root, contextlib.redirect_stdout(StringIO()) as said, \
                contextlib.redirect_stderr(said):
            simulator_tests(Path(root).resolve(), scenario)
        say(*said.getvalue().splitlines())

    def ran(self, scenario, **options):
        """(status, what it printed, the records it left)."""
        with tempfile.TemporaryDirectory() as temporary:
            results = Path(temporary).resolve() / "results"
            with contextlib.redirect_stdout(StringIO()) as said, contextlib.redirect_stderr(said), \
                    patch.dict(os.environ, {parallel.RESULTS_VARIABLE: str(results),
                                            lane_record.RUN_VARIABLE: "now"}):
                status = simulator_tests(results.parent, scenario, **options)
            measured = lane_record.measure(said.getvalue(), results)
            kept = {path.stem: json.loads(path.read_text()) for path in results.glob(f"{matrix.KEPT}/*.json")}
        return status, said.getvalue(), measured, kept

    def scenario(self, name):
        return next(found for found in lane_record_contract.SCENARIOS if found.name == name)

    def test_a_cleanup_that_was_not_confirmed_fails_the_run_whatever_its_record_counts(self):
        status, _, measured, _ = self.ran(self.scenario("cleanup failed"))
        self.assertEqual((status, measured.counted, measured.gaps), (1, (2, 0), []))

    def test_shards_are_shares_of_their_devices_one_record(self):
        status, said, measured, _ = self.ran(self.scenario("failing"), shards=2)
        record, = measured.records
        self.assertEqual((status, record["part"], record["complete"], measured.counted), (1, "one", True, (2, 0)))
        self.assertEqual(record["failures"], [{"name": "Suite/testB()", "location": "/src/T.swift:7"}])
        self.assertEqual([found["path"] for found in record["artifacts"] if found["kind"] == "tests"],
                         ["simulator-tests/one-1.json", "simulator-tests/one-2.json"])
        self.assertIsNone(lane_results.counted(measured.residual), said)

    def test_a_run_that_counts_nothing_or_is_stopped_at_its_limit_is_incomplete(self):
        _, _, measured, _ = self.ran(self.scenario("passing"), unreadable=("one",))
        self.assertEqual([(found["complete"], found["counts"], found["incompleteBecause"])
                          for found in measured.records], [(False, None, "no test counts could be read")])
        stopped = lane_record_contract.Scenario("stopped", {"one": [("Suite/testA", "passed")]}, ("one",))
        status, _, measured, _ = self.ran(stopped, stopped_by=processes.TimedOut("stand-in"))
        self.assertEqual(status, lane_results.UNMEASURED)
        self.assertEqual(measured.records[0]["incompleteBecause"], f"the tests exceeded {processes.DEFAULT_LIMIT}s")

    def test_a_failed_run_that_names_no_failed_test_leaves_its_record_incomplete(self):
        status, _, measured, _ = self.ran(self.scenario("passing"), crashed=("one",))
        self.assertEqual((status, [(found["complete"], found["counts"]["passed"], found["incompleteBecause"])
                                   for found in measured.records]),
                         (1, [(False, 2, "the tests failed with status 65 and name no failed test")]))

    def test_a_shard_that_gave_no_outcomes_leaves_its_devices_record_incomplete(self):
        status, _, measured, _ = self.ran(self.scenario("passing"), shards=2, unbooted=("one-2",))
        record, = measured.records
        self.assertEqual((status, record["complete"], record["counts"]["passed"], record["incompleteBecause"]),
                         (lane_results.UNMEASURED, False, 1, "one-2 gave no test outcomes"))

    def test_the_bundles_diagnostics_stay_in_the_platforms_own_files(self):
        _, _, _, kept = self.ran(self.scenario("failing"))
        record = kept["one"]
        self.assertEqual(list(record), ["run", "keptBy", "status", "seconds", "log", "resultLines", "summary",
                                        "suiteSeconds", "tests", "bundleUnread"])
        self.assertEqual(record["tests"][1]["issues"][0]["message"], "XCTAssert failed")

    def test_new_wording_changes_no_count_or_verdict_of_a_record(self):
        def outcomes():
            status, said, measured, _ = self.ran(self.scenario("two parts"))
            return (status, measured.counted, measured.totals,
                    [failure for found in measured.records for failure in found["failures"]],
                    measured.unmeasured), said
        before, said = outcomes()
        with patch.object(runner, "outcome", lambda status: "GOOD" if status == 0 else "BAD"), \
                patch.object(mobile_results, "case_line", lambda name, case: "reworded"):
            after, reworded = outcomes()
        self.assertEqual(before, after)
        self.assertIn("BAD two:", reworded)


class KeepTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        tools = self.root / "bin"
        tools.mkdir()
        (tools / "xcrun").write_text("#!" + sys.executable + "\n" + FAKE_XCRUN)
        host_isolation.executable(tools / "xcrun")
        self.log = self.root / "test.log"
        self.log.write_text(LOG)
        self.bundle = self.root / "smoke.xcresult"
        self.results = self.root / "lane-results"
        self.kept = self.results / matrix.KEPT
        environment = {key: value for key, value in os.environ.items() if key != parallel.RESULTS_VARIABLE}
        environment["PATH"] = f"{tools}{os.pathsep}{os.environ['PATH']}"
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fixture(self, cases=CASES, result="Passed"):
        self.bundle.mkdir()
        (self.bundle / "summary.json").write_text(json.dumps({"result": result, "totalTestCount": len(cases)}))
        (self.bundle / "tests.json").write_text(json.dumps({"testNodes": [{"name": "Plan", "nodeType": "Test Plan", "children": [
            {"name": "App", "nodeType": "UI test bundle", "children": [{"name": "Smoke", "nodeType": "Test Suite", "children": cases}]}]}]}))

    def keep(self, *extra, name="iPhone-17-Pro", status="0", bundle=None):
        out, error = StringIO(), StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(error):
            result = cli.main(["apple", "results", "keep", "--log", str(self.log), "--bundle", str(bundle or self.bundle),
                               "--name", name, "--status", status, *extra])
        return result, out.getvalue() + error.getvalue()

    def record(self, name="iPhone-17-Pro"):
        return json.loads((self.kept / f"{name}.json").read_text())

    def test_a_passing_run_keeps_and_prints_each_test_with_every_outcome_distinct(self):
        self.fixture()
        os.environ[parallel.RESULTS_VARIABLE] = str(self.results)
        status, output = self.keep()
        self.assertEqual(status, 0, output)
        self.assertEqual(sorted(path.name for path in self.kept.iterdir()), ["iPhone-17-Pro.json", "iPhone-17-Pro.log"])
        record = self.record()
        self.assertEqual([(test["test"], test["outcome"], test["seconds"]) for test in record["tests"]], [
            ("Smoke/testOpens()", "passed", 1.25), ("Smoke/testBroken()", "failed", 0.5),
            ("Smoke/testOptional()", "skipped", 0.0), ("Smoke/testKnown()", "expected failure", 0.1),
            ("Smoke/testBusy()", "unmeasured", 0.0), ("Smoke/testLost()", "passed", None),
            ("Smoke/testOdd()", "unmeasured", 0.2)])
        self.assertEqual(record["tests"][4]["reason"], "the host was busy")
        self.assertIn("'Mystery'", record["tests"][6]["reason"])
        self.assertEqual((record["run"], record["status"], record["bundleUnread"]), ("iPhone-17-Pro", 0, None))
        self.assertEqual(record["summary"]["totalTestCount"], len(CASES))
        # Only the log's lines that give an outcome.
        self.assertEqual((self.kept / "iPhone-17-Pro.log").read_text().splitlines(),
                         ["Test Case '-[UI.Smoke testOpens]' passed (1.250 seconds).",
                          "\t Executed 5 tests, with 2 tests skipped and 0 failures (0 unexpected) in 2.0 (2.0) seconds"])
        for line in ("iPhone-17-Pro: passed 1.250s Smoke/testOpens()", "iPhone-17-Pro: failed 0.500s Smoke/testBroken()",
                     "iPhone-17-Pro: skipped 0.000s Smoke/testOptional()", "iPhone-17-Pro: expected failure 0.100s Smoke/testKnown()",
                     "iPhone-17-Pro: unmeasured 0.000s Smoke/testBusy() (the host was busy)",
                     "iPhone-17-Pro: passed no time Smoke/testLost()"):
            self.assertIn(line + "\n", output)
        self.assertIn("iPhone-17-Pro: 2 passed, 1 failed, 1 skipped, 1 expected failure, 2 unmeasured (xcodebuild status 0)\n", output)
        self.assertIn(f"iPhone-17-Pro: kept in {self.kept}\n", output)
        # The bundle stays where it is: only the small files are kept.
        self.assertFalse(list(self.results.rglob("*.xcresult")))
        self.assertEqual(len(list(self.results.rglob("*"))), 3)

    def test_history_reads_the_latest_retained_results_for_an_exact_test_and_lane(self):
        store = self.root / "store"
        older, newer = "a" * 40, "b" * 40

        def kept(commit, lane, name, outcome, by="qk simulator-tests"):
            folder = store / commit / f"{lane}.results" / name / matrix.KEPT
            folder.mkdir(parents=True)
            path = folder / "iPhone.json"
            path.write_text(json.dumps({"run": "iPhone", "keptBy": by, "bundleUnread": None, "tests": [
                {"test": "Smoke/testOpens()", "outcome": outcome, "seconds": 2},
                {"test": "Smoke/testOpensAgain()", "outcome": "failed", "seconds": 3},
            ]}))
            return path

        kept(older, "ios-tests", "old", "failed")
        kept(newer, "ios-tests", "new", "passed", run_results.KEPT_BY)
        kept(newer, "ios-tests", "optional", "skipped")
        kept(newer, "ios-tests", "foreign", "failed", "another command")
        kept(newer, "other", "other-lane", "failed")
        kept(newer, "ios-tests", "broken", "failed").write_text("[")
        sound = StringIO()
        with patch.object(run_results.remote, "store", return_value=store) as lookup, contextlib.redirect_stdout(sound):
            self.assertEqual(cli.main(["--project", str(self.root), "apple", "results", "history", "ios-tests",
                                       "Smoke/testOpens()"]), 0)

        lookup.assert_called_once_with(self.root)
        output = sound.getvalue()
        self.assertIn(f"{older[:12]} old/simulator-tests/iPhone.json: failed 2.000s Smoke/testOpens()", output)
        self.assertIn(f"{newer[:12]} new/simulator-tests/iPhone.json: passed 2.000s Smoke/testOpens()", output)
        self.assertIn(f"{newer[:12]} optional/simulator-tests/iPhone.json: skipped 2.000s Smoke/testOpens()", output)
        self.assertIn("1 passed, 1 failed, 1 skipped", output)
        self.assertIn("could not be read", output)
        for excluded in ("testOpensAgain", "foreign", "other-lane"):
            self.assertNotIn(excluded, output)

    def test_history_reads_each_attempt_a_rerun_at_one_commit_kept(self):
        store, commit = self.root / "store", "c" * 40
        results = self.root / "run-results"

        def run(outcome):
            shutil.rmtree(results, ignore_errors=True)
            (results / matrix.KEPT).mkdir(parents=True)
            (results / matrix.KEPT / "iPhone.json").write_text(json.dumps({
                "run": "iPhone", "keptBy": run_results.KEPT_BY, "bundleUnread": None,
                "tests": [{"test": "Smoke/testOpens()", "outcome": outcome, "seconds": 1}]}))
            remote.keep(store / commit, "ios-tests", {"lane": "ios-tests"}, results)

        # The gate failed, then passed on a rerun at the same commit: both stay, and history counts both.
        run("failed")
        run("passed")
        lines = []
        with patch.object(run_results.remote, "store", return_value=store):
            self.assertEqual(run_results.history(self.root, "ios-tests", "Smoke/testOpens()", lines.append), 0)
        self.assertIn(f"{commit[:12]} attempt 1 simulator-tests/iPhone.json: failed 1.000s Smoke/testOpens()", lines)
        self.assertIn(f"{commit[:12]} attempt 2 simulator-tests/iPhone.json: passed 1.000s Smoke/testOpens()", lines)
        self.assertIn("ios-tests: 1 passed, 1 failed, 0 skipped, 0 expected failure, 0 unmeasured", lines)
        # A third run that kept no results leaves both attempts readable.
        remote.keep(store / commit, "ios-tests", {"lane": "ios-tests"})
        again = []
        with patch.object(run_results.remote, "store", return_value=store):
            self.assertEqual(run_results.history(self.root, "ios-tests", "Smoke/testOpens()", again.append), 0)
        self.assertIn("ios-tests: 1 passed, 1 failed, 0 skipped, 0 expected failure, 0 unmeasured", again)

    def test_history_says_how_many_runs_pruning_left_it_unable_to_count(self):
        store, results = self.root / "store", self.root / "run-results"
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait()

        def run(commit, outcome, status):
            shutil.rmtree(results, ignore_errors=True)
            (results / matrix.KEPT).mkdir(parents=True)
            (results / matrix.KEPT / "iPhone.json").write_text(json.dumps({
                "run": "iPhone", "keptBy": run_results.KEPT_BY, "bundleUnread": None,
                "tests": [{"test": "Smoke/testOpens()", "outcome": outcome, "seconds": 1}]}))
            receipt = {"lane": "ios-tests", "result": {"exitStatus": status, "outcome": "passed" if status == 0 else "failed"}}
            with patch.object(remote.os, "getpid", return_value=ended.pid):
                remote.keep(store / commit, "ios-tests", receipt, results)
            stamp = 1_000_000 + len(list(store.iterdir()))
            os.utime(store / commit / "ios-tests.json", (stamp, stamp))

        def read():
            lines = []
            with patch.object(run_results.remote, "store", return_value=store):
                self.assertEqual(run_results.history(self.root, "ios-tests", "Smoke/testOpens()", lines.append), 0)
            return lines

        run("a" * 40, "passed", 0)
        run("b" * 40, "failed", 1)
        run("c" * 40, "passed", 0)
        # Nothing is pruned yet, so nothing is uncounted.
        self.assertFalse([line for line in read() if "cannot be counted" in line])
        self.assertEqual(len(remote.prune_results(store)), 1)
        lines = read()
        self.assertIn("ios-tests: 1 passed, 1 failed, 0 skipped, 0 expected failure, 0 unmeasured", lines)
        self.assertTrue(any(line.startswith("ios-tests: 1 run whose kept results were removed") and "cannot be counted" in line
                            for line in lines), lines)

    def test_history_distinguishes_no_retained_observations(self):
        lines = []
        with patch.object(run_results.remote, "store", return_value=self.root):
            self.assertEqual(run_results.history(self.root, "ios-tests", "Smoke/testOpens()", lines.append), 0)
        self.assertIn("ios-tests: no retained result names Smoke/testOpens()", lines)

    def test_history_matches_an_identifier_url_even_when_printed_ids_are_shared(self):
        identity = "test://com.apple.xcode/Example/FirstUI/Smoke/testBroken"
        other = "test://com.apple.xcode/Example/SecondUI/Smoke/testBroken"
        folder = self.root / ("a" * 40) / "ios-tests.results" / matrix.KEPT
        folder.mkdir(parents=True)
        (folder / "device.json").write_text(json.dumps({
            "run": "device", "keptBy": run_results.KEPT_BY, "tests": [
                {"test": "Smoke/testBroken()", "identifierURL": identity, "outcome": "failed", "seconds": 2},
                {"test": "Smoke/testBroken()", "identifierURL": other, "outcome": "passed", "seconds": 3},
                {"test": "Smoke/testBroken()", "outcome": "passed", "seconds": 4},
            ],
        }))
        lines, by_name = [], []
        with patch.object(run_results.remote, "store", return_value=self.root):
            self.assertEqual(run_results.history(self.root, "ios-tests", identity, lines.append), 0)
            self.assertEqual(run_results.history(self.root, "ios-tests", "Smoke/testBroken()", by_name.append), 0)
        self.assertIn("aaaaaaaaaaaa simulator-tests/device.json: failed 2.000s Smoke/testBroken()", lines)
        self.assertIn("ios-tests: 0 passed, 1 failed, 0 skipped, 0 expected failure, 0 unmeasured", lines)
        self.assertIn("ios-tests: retained observations for Smoke/testBroken() have different recorded identities", by_name)
        self.assertIn(f"ios-tests ({identity}): 0 passed, 1 failed, 0 skipped, 0 expected failure, 0 unmeasured", by_name)
        self.assertIn(f"ios-tests ({other}): 1 passed, 0 failed, 0 skipped, 0 expected failure, 0 unmeasured", by_name)
        self.assertIn("ios-tests (without an identifier URL): 1 passed, 0 failed, 0 skipped, 0 expected failure, 0 unmeasured",
                      by_name)
        self.assertFalse(any(line.startswith("ios-tests: 2 passed") for line in by_name))

    def test_a_failed_run_keeps_the_same_record_with_its_status(self):
        identity = "test://com.apple.xcode/Example/UI/Smoke/testBroken"
        self.fixture([{**case("testBroken", "Failed", 0.5), "nodeIdentifierURL": identity}], "Failed")
        status, output = self.keep("--results", str(self.results), status="65")
        self.assertEqual(status, 0, output)
        record = self.record()
        self.assertEqual((record["status"], record["tests"][0]["outcome"]), (65, "failed"))
        self.assertEqual(record["tests"][0]["identifierURL"], identity)
        evidence = self.results / "failures/simulator-tests/iPhone-17-Pro/failures.json"
        self.assertEqual(json.loads(evidence.read_text())["failedTests"],
                         [{"test": "Smoke/testBroken()", "identifierURL": identity, "failures": []}])

    def test_keeps_every_parameterized_issue_and_counts_only_the_test(self):
        location = {"filePath": "/Tests/Smoke.swift", "lineNumber": 12}
        first = {"name": "Expectation failed: value == 0", "nodeType": "Failure Message", "sourceLocation": location}
        second = {"name": "First measured value\nSecond line", "nodeType": "Failure Message"}
        third = {"name": "Another measured value", "nodeType": "Failure Message"}
        arguments = [{"name": f"value: {value}", "nodeType": "Arguments", "children": list(issues)}
                     for value, issues in ((1, (first, second)), (2, (third, second)))]
        self.fixture([case("measure", "Failed", 0.5, *arguments), case("testOpens", "Passed", 1.25)], "Failed")

        status, output = self.keep("--results", str(self.results), status="65")
        self.assertEqual(status, 0, output)
        self.assertIn("1 passed, 1 failed, 0 skipped", output)
        failed, passed = self.record()["tests"]
        self.assertEqual(failed["issues"], [{"message": first["name"], "sourceLocation": location},
                                           {"message": second["name"]}, {"message": third["name"]},
                                           {"message": second["name"]}])
        self.assertNotIn("issues", passed)
        evidence = self.results / "failures/simulator-tests/iPhone-17-Pro"
        kept = json.loads((evidence / "failures.json").read_text())["failedTests"]
        self.assertEqual(kept, [{"test": "Smoke/measure()", "failures": [
            {"message": first["name"], "file": "/Tests/Smoke.swift", "line": 12},
            {"message": second["name"]}, {"message": third["name"]}, {"message": second["name"]}]}])
        self.assertIn("/Tests/Smoke.swift:12: Expectation failed", (evidence / "failures.txt").read_text())
        self.assertIn("  Second line", (evidence / "failures.txt").read_text())

    def test_keeps_swift_issue_comments_that_the_bundle_can_omit(self):
        scope = {"name": "Known issue scope", "nodeType": "Expected Failure"}
        self.fixture([case("testKnown", "Expected Failure", 0.1, scope)])
        known_issue = "━ Test testKnown() recorded a known issue at SmokeTests.swift:24:21: Issue recorded"
        known_outcome = "━ Test testKnown() passed after 0.001 seconds with 1 known issue."
        self.log.write_text(f"{known_issue}\n↳ First line\n  Second line\n↳ Known issue scope\n"
                            f"other console output\n  unrelated indented output\n{known_outcome}\n")
        status, output = self.keep("--results", str(self.results))
        self.assertEqual(status, 0, output)
        self.assertEqual((self.kept / "iPhone-17-Pro.log").read_text().splitlines(),
                         [known_issue, "↳ First line", "  Second line", "↳ Known issue scope", known_outcome])
        recorded = self.record()["tests"][0]
        self.assertEqual(recorded["outcome"], "expected failure")
        self.assertEqual(recorded["issues"], [{"message": scope["name"], "expected": True}])

    def test_keeps_selected_timed_activities_under_their_test(self):
        identifier_url = "test://com.apple.xcode/Example/UI/Smoke/testOpens"
        opens = {**case("testOpens", "Passed", 10), "nodeIdentifierURL": identifier_url}
        self.fixture([opens, case("testBroken", "Failed", 5), case("testLost", "Passed", 3)])
        (self.bundle / "activities.json").write_text(json.dumps({
            identifier_url: {"testRuns": [
                {"activities": [{"title": "Setup", "childActivities": [
                    {"title": "Files Recents still loading after 30 s"},
                    {"title": "Files Recents loaded after 5 s"},
                    {"title": "Files Recents loaded after retry"},
                ]}]},
                {"activities": [{"title": "Files Recents loaded after 0 s"}]},
            ]},
            "Smoke/testBroken()": {"testRuns": [{"activities": [{"title": "Setup"}]}]},
        }))
        status, output = self.keep("--results", str(self.results), "--activity-timing-prefix",
                                   "Files Recents loaded after", status="65")
        self.assertEqual(status, 0, output)
        self.assertEqual(self.record()["status"], 65)
        opened, broken, lost = self.record()["tests"]
        self.assertEqual(opened["seconds"], 10)
        self.assertEqual(opened["activities"], [
            {"title": "Files Recents loaded after 5 s", "seconds": 5},
            {"title": "Files Recents loaded after 0 s", "seconds": 0},
        ])
        self.assertEqual(broken["activities"], [])
        self.assertIsNone(lost["activities"])
        self.assertIn("Smoke/testOpens(): Files Recents loaded after 5 s", output)
        self.assertIn("Smoke/testLost(): activity timings could not be read", output)
        self.assertNotIn("still loading", output)
        self.assertNotIn("after retry", output)

    def in_lane(self, *runs, then="", status=0):
        """Keep each of runs, (name, cases, xcodebuild's status), in a lane's own results, and judge that lane, whose
        command exited status after printing then: (its status and unmeasured tests, its summary's lines)."""
        lane = self.root / "lane"
        results, said = lane / "results", []
        results.mkdir(parents=True)
        with patch.dict(os.environ, {parallel.RESULTS_VARIABLE: str(results)}):
            for name, cases, ran in runs:
                shutil.rmtree(self.bundle, ignore_errors=True)
                self.fixture(cases)
                run_results.keep(self.log, self.bundle, name, ran, out=said.append)
        log = "".join(f"{line}\n" for line in said) + then
        (lane / "run.log").write_text(log)
        self.assertEqual(lane_record.read(results), ([], []), "keep writes no lane-result record")
        with contextlib.redirect_stderr(StringIO()):
            judged = cli.judge({}, status, log, results=results)
        report = lane_report.Report()
        report.begin(lane, "smoke")
        report.ran_here(lane)
        return judged, report.lines(judged[0], None)

    def test_a_retry_kept_under_another_name_leaves_its_lane_passed(self):
        judged, _ = self.in_lane(("first", [case("testOpens", "Failed", 1)], 65),
                                 ("retry", [case("testOpens", "Passed", 1)], 0))
        self.assertEqual(judged, (0, []))

    def test_another_runners_failing_test_beside_a_kept_result_is_named(self):
        pytest = ("FAILED tests/test_x.py::test_boom - assert 0\n"
                  "============ 1 failed, 29 passed in 1.00s ============\n")
        judged, summary = self.in_lane(("kept", [case("testOpens", "Passed", 1)], 0), then=pytest, status=1)
        self.assertEqual(judged[0], 1)
        self.assertIn("  failed: tests/test_x.py::test_boom", summary)

    def test_a_run_with_no_readable_results_says_so_and_is_not_success(self):
        unreadable = self.root / "unreadable.xcresult"
        unreadable.mkdir()
        empty = self.root / "empty.xcresult"
        empty.mkdir()
        (empty / "summary.json").write_text(json.dumps({"result": "Passed", "totalTestCount": 0}))
        (empty / "tests.json").write_text(json.dumps({"testNodes": []}))
        for bundle, reason, tests in ((self.root / "absent.xcresult", "no result bundle at", None),
                                      (unreadable, "could not read the result bundle's test results", None),
                                      (empty, "records no test case", [])):
            with self.subTest(bundle.name):
                status, output = self.keep("--results", str(self.results), name=bundle.stem, bundle=bundle)
                self.assertEqual(status, lane_results.UNMEASURED, output)
                self.assertRegex(output, rf"UNMEASURED {bundle.stem}: no test's outcome is known, whatever xcodebuild's status 0 says: .*{reason}")
                self.assertNotIn(" passed,", output)
                record = self.record(bundle.stem)
                self.assertEqual(record["tests"], tests)
                self.assertIn(reason, record["bundleUnread"])
                self.assertEqual(record["status"], 0)

    def test_outside_a_lane_it_prints_and_says_nothing_was_kept(self):
        self.fixture()
        status, output = self.keep()
        self.assertEqual(status, 0, output)
        self.assertIn("iPhone-17-Pro: passed 1.250s Smoke/testOpens()\n", output)
        self.assertIn("not kept: no lane gave it a results directory", output)
        self.assertFalse(self.results.exists())

    def test_nothing_written_is_a_failure(self):
        self.fixture()
        self.results.write_text("a file where the directory goes")
        status, output = self.keep("--results", str(self.results))
        self.assertEqual(status, 1, output)
        self.assertIn("were not kept", output)

    def test_a_record_already_kept_is_left_alone(self):
        # The negative control: a run `qk apple simulator-tests` kept writes this name itself, in this format.
        self.fixture()
        record = matrix.bundle_record(self.bundle)
        self.assertEqual(matrix.kept("iPhone-17-Pro-1", self.log, record, 0, 12, self.results), self.kept)
        before = {path.name: path.read_bytes() for path in self.kept.iterdir()}
        status, output = self.keep("--results", str(self.results), name="iPhone-17-Pro-1", status="65")
        self.assertEqual(status, 1, output)
        self.assertIn("iPhone-17-Pro-1 is already kept", output)
        self.assertEqual({path.name: path.read_bytes() for path in self.kept.iterdir()}, before)
        # Another name is not refused, and its record has the same fields: one format, not two.
        status, output = self.keep("--results", str(self.results), name="iPad")
        self.assertEqual(status, 0, output)
        self.assertEqual(set(self.record("iPad")), set(self.record("iPhone-17-Pro-1")))

    def test_a_name_that_is_not_plain_is_refused(self):
        self.fixture()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(StringIO()):
            self.keep("--results", str(self.results), name="../elsewhere")
        self.assertFalse(self.results.exists())

    def lane(self, *command):
        project = self.root / "project"
        project.mkdir()
        # The plugin that reports kept results is the project's: the --project after the launcher's names whose
        # plugins load (vocaro/queuekeeper#345).
        (project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "P", "plugins": ["queuekeeper_apple"],
                                                              "lanes": {"smoke": {"command": list(command)}}}))
        finished = subprocess.run([sys.executable, str(ENG), "--project", str(project), "run", "smoke"], cwd=project,
                                  capture_output=True, text=True, env=os.environ)
        return finished, project / ".build/queuekeeper/smoke/results"

    def test_a_lane_that_calls_it_shows_each_test_in_eng_runs_output_and_keeps_them_in_its_results(self):
        self.fixture([case("testOpens", "Passed", 1.25)])
        finished, results = self.lane(sys.executable, str(ENG), "apple", "results", "keep", "--log", str(self.log), "--bundle", str(self.bundle),
                                      "--name", "iPhone-17-Pro", "--status", "0")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("iPhone-17-Pro: passed 1.250s Smoke/testOpens()", finished.stdout + finished.stderr)
        record = json.loads((results / matrix.KEPT / "iPhone-17-Pro.json").read_text())
        self.assertEqual(record["tests"], [{"test": "Smoke/testOpens()", "outcome": "passed", "seconds": 1.25}])

    def test_a_lane_that_does_not_call_it_keeps_nothing(self):
        finished, results = self.lane(sys.executable, "-c", "print('Executed 1 test, with 0 failures')")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertFalse((results / matrix.KEPT).exists())
        self.assertNotIn("per-test results", finished.stdout + finished.stderr)

    def test_eng_run_does_not_print_a_lanes_own_simulator_tests_records(self):
        # The negative control: a lane through qk apple simulator-tests keeps its lines and JSON, and its gate's output is unchanged.
        self.fixture([case("testOpens", "Passed", 1.25)])
        matrix.kept("iPhone-17-Pro-1", self.log, matrix.bundle_record(self.bundle), 0, 12, self.results)
        out = StringIO()
        with contextlib.redirect_stdout(out): run_results.report(self.results)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(self.record("iPhone-17-Pro-1")["keptBy"], "qk simulator-tests")

    def test_report_reads_a_groups_lanes_says_when_results_are_unread_and_survives_a_damaged_record(self):
        lanes = {"left": {"run": "iPhone", "keptBy": run_results.KEPT_BY, "status": 0, "bundleUnread": None,
                          "tests": [{"test": "T/a()", "outcome": "passed", "seconds": 0.5}]},
                 "right": {"run": "iPad", "keptBy": run_results.KEPT_BY, "status": 0, "tests": None, "bundleUnread": "no result bundle at x"}}
        for lane, record in lanes.items():
            (self.results / lane / matrix.KEPT).mkdir(parents=True)
            (self.results / lane / matrix.KEPT / f"{record['run']}.json").write_text(json.dumps(record))
        (self.results / "left" / matrix.KEPT / "damaged.json").write_text("{")
        out = StringIO()
        with contextlib.redirect_stdout(out): run_results.report(self.results)
        self.assertIn("iPhone: passed 0.500s T/a()\n", out.getvalue())
        self.assertIn("iPhone: 1 passed, 0 failed, 0 skipped, 0 expected failure, 0 unmeasured (xcodebuild status 0)\n", out.getvalue())
        self.assertIn("UNMEASURED iPad: no test's outcome is known, whatever xcodebuild's status 0 says: no result bundle at x\n", out.getvalue())
        self.assertRegex(out.getvalue(), r"damaged\.json could not be read")



def outcomes(*each):
    return [{"test": f"T/test{number}()", "outcome": outcome} for number, outcome in enumerate(each)]


class KeptCounts(unittest.TestCase):
    """qk run's summary counts what this plugin reads of the per-device results, for a run with no lane-result record
    (vocaro/queuekeeper#548 and vocaro/queuekeeper#648)."""

    TEN = outcomes("failed", "failed", "skipped", *["passed"] * 7)
    # The end of one device's log, as an unsharded run quotes it: it leaves the other device out.
    TAIL = "FAIL iPad: Executed 10 tests, 1 skipped, 2 failed in 3s; log: x\n"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        (self.directory / "results").mkdir()

    def write(self, path, value):
        path = self.directory / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))

    def device(self, name, tests, within=""):
        self.write(f"results/{within}simulator-tests/{name}.json", {"run": name, "tests": tests})

    def said(self, log="built\n", status=0, group=None):
        report = lane_report.Report()
        report.root, report.lane, report.group = self.directory, "ui", group and list(group)
        if group:
            for member, text in group.items(): self.write(f"lanes/{member}.log", text)
        else:
            self.write("run.log", log)
        with patch.object(lane_report.remote, "dispatch", return_value=(self.directory, "worker")), \
                patch.object(plugins, "KEPT_COUNTS", [run_results.counts]):
            return next(line for line in report.lines(status, None) if line.startswith("  tests: "))[len("  tests: "):]

    def test_the_plugin_registers_its_readers(self):
        self.assertIn(run_results.counts, plugins.KEPT_COUNTS)
        self.assertIn(run_results.LOG_TOTAL, plugins.LOG_TOTALS)

    def test_the_kept_totals_count_both_devices_even_when_only_one_xctest_total_is_echoed(self):
        iphone = "iPhone: 14 passed, 0 failed, 0 skipped, 0 expected failure, 0 unmeasured (xcodebuild status 0)"
        ipad = "iPad: 13 passed, 1 failed, 0 skipped, 0 expected failure, 0 unmeasured (xcodebuild status 65)"
        for raw in ("", "Test Suite 'All tests' passed at noon.\nExecuted 14 tests, with 0 failures\n",
                    "PASS iPad: Executed 16 tests\n"):
            with self.subTest(raw=raw):
                counts = lane_report.counts(f"{raw}{iphone}\n{ipad}\n")
                self.assertEqual((counts["passed"], counts["failed"], counts["ran"]), (27, 1, 28))
        counts = lane_report.counts(
            "iPad: 7 passed, 1 failed, 0 skipped, 0 expected failure, 0 unmeasured (xcodebuild status 65)\n"
            "iPhone: 7 passed, 1 failed, 0 skipped, 0 expected failure, 0 unmeasured (xcodebuild status 65)\n"
        )
        self.assertEqual((counts["passed"], counts["failed"]), (14, 2))

    def test_both_devices_count_though_the_log_quotes_one(self):
        self.device("iPhone", self.TEN)
        self.device("iPad", self.TEN)
        self.assertEqual(self.said(self.TAIL, 1), "14 passed, 4 failed, 2 skipped, 0 unmeasured")

    def test_a_log_with_no_totals_counts_from_the_devices(self):
        self.device("iPhone", self.TEN[2:])
        self.assertEqual(self.said(), "7 passed, 0 failed, 1 skipped, 0 unmeasured")

    def test_a_log_that_counts_more_than_the_files_stands(self):
        self.device("iPhone", outcomes("passed"))
        self.assertEqual(self.said("Ran 30 tests in 1s\n\nOK\n"), "30 passed, 0 failed, 0 skipped, 0 unmeasured")

    def test_an_older_toolkits_record_and_unreadable_ones(self):
        self.device("a", outcomes("passed", "expected failure", "interrupted", "skipped") + ["junk", {"outcome": 3}])
        self.device("b", outcomes("passed"), within="nested/ios/")
        self.write("results/simulator-tests/bad.json", "{")
        self.write("results/simulator-tests/series.json", {"runs": 3})
        self.write("results/simulator-tests/list.json", [1])
        self.assertEqual(run_results.counts(self.directory / "results"),
                         {"passed": 3, "failed": 0, "skipped": 1, "unmeasured": 1})

    def test_no_test_is_no_count(self):
        self.assertIsNone(run_results.counts(self.directory / "absent"))
        self.device("a", [])
        self.assertIsNone(run_results.counts(self.directory / "results"))

    def test_a_group_counts_each_members_files(self):
        self.device("a", self.TEN, within="ios/")
        self.device("a", outcomes("passed"), within="mac/")
        self.assertEqual(self.said(status=1, group={"ios": self.TAIL, "mac": "built\n"}),
                         "8 passed, 2 failed, 1 skipped, 0 unmeasured; no test counts from mac")

    def test_a_group_member_without_a_record_counts_from_its_files_beside_one_with(self):
        self.write("results/unit/lane-results/u.json", {
            "schema": "queuekeeper.lane-result", "schemaVersion": 1, "producer": "p", "part": "u", "run": None,
            "complete": True, "counts": {"passed": 5, "failed": 0, "skipped": 0, "unmeasured": 0}})
        self.device("a", outcomes("passed", "passed", "skipped"), within="ios/")
        self.assertEqual(self.said(group={"unit": "x\n", "ios": "built\n"}), "7 passed, 0 failed, 1 skipped, 0 unmeasured")

if __name__ == "__main__":
    unittest.main()

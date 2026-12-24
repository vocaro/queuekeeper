"""The lane-result record (queuekeeper.lane_record): what it refuses, that it is counted once and over a runner's
prose, that nothing partial or of another run is taken for a measurement, and that a lane without one reads as before."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import cli, lane_record, lane_report, lane_results, parallel
from test_support import lane_record_contract

SOURCE = Path(__file__).resolve().parents[2] / "src/python"
ENG = Path(__file__).resolve().parents[2] / "scripts/qk"
XCODE = ("Test Case '-[Mod.ReaderTests testPage]' passed (0.1 seconds).\n"
         "Test Suite 'All tests' passed at 2026-11-07 10:00:00.000.\n"
         "\t Executed 5 tests, with 1 test skipped and 0 failures (0 unexpected) in 0.1 (0.2) seconds\n")
PYTEST = "========= 4 passed, 1 skipped in 0.51s =========\n"
UNITTEST = "Ran 3 tests in 0.1s\n\nOK\n"


def synthetic(scenario, results, say, wording="{part}: Executed {ran} tests, with {skipped} tests skipped"):
    """A producer: a record before each part's tests and one after, and a totals line in its own words."""
    for part, tests in scenario.parts.items():
        lane_record.write("synthetic", part, complete=False)
        counts = {outcome: scenario.repeats * sum(found == outcome for _, found in tests)
                  for outcome in lane_record.OUTCOMES}
        line = wording.format(part=part, ran=len(tests), skipped=counts["skipped"] + counts["unmeasured"])
        say(f"{part}: starting")
        raw = Path(results) / f"{part}.raw"
        raw.write_text(json.dumps(tests))
        # A killed part says and records nothing more.
        if part in scenario.unfinished: continue
        say(line)
        lane_record.write("synthetic", part, complete=True, counts=counts, echoed=[line],
                          failures=[{"name": name, "location": "tests/x.py:1"} for name, found in tests if found == "failed"],
                          unmeasured_tests=[{"name": name, "reason": "no model"} for name, found in tests
                                            if found == "unmeasured"],
                          artifacts=[{"kind": "raw", "path": raw.name}],
                          repeats=scenario.repeats if scenario.repeats > 1 else None)


class SyntheticProducer(lane_record_contract.ProducerContract, unittest.TestCase):
    produce = staticmethod(synthetic)


class Records(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.results = Path(temporary.name).resolve()
        # judge prints the unmeasured tests it finds, and the gate that runs this module reads its own log for such lines.
        self.enterContext(contextlib.redirect_stderr(StringIO()))
        self.enterContext(contextlib.redirect_stdout(StringIO()))

    def write(self, part="one", passed=2, failed=0, skipped=0, unmeasured=0, results=None, token=None, **fields):
        environment = {} if token is None else {lane_record.RUN_VARIABLE: token}
        fields.setdefault("complete", True)
        return lane_record.write("synthetic", part, results=results or self.results, environment=environment,
                                 counts={"passed": passed, "failed": failed, "skipped": skipped,
                                         "unmeasured": unmeasured}, **fields)

    def test_the_record_says_its_schema_and_replaces_the_same_parts_earlier_one(self):
        first = lane_record.write("synthetic", "iPhone 17/Pro", complete=False, results=self.results, environment={})
        second = self.write("iPhone 17/Pro")
        self.assertEqual(first, second)
        self.assertEqual(first.parent, self.results / lane_record.FOLDER)
        (record,), problems = lane_record.read(self.results)
        self.assertEqual((record["schema"], record["schemaVersion"], record["complete"], problems),
                         ("queuekeeper.lane-result", 1, True, []))

    def test_a_part_counts_apart_only_when_its_record_asks(self):
        self.write("phone", passed=3, skipped=1, unmeasured=1, counted_apart=True)
        self.write("pad", passed=2)
        found = lane_record.measure("", self.results)
        self.assertEqual((found.counted, found.apart), ((7, 2), {"phone": (5, 2)}))
        records, _ = lane_record.read(self.results)
        self.assertEqual({record["part"]: record.get("countedApart") for record in records}, {"phone": True, "pad": None})
        # A record without counts, as of an interrupted part, counts nothing.
        lane_record.write("synthetic", "phone", complete=False, counted_apart=True, results=self.results, environment={})
        self.assertEqual(lane_record.measure("", self.results).apart, {})
        with self.assertRaisesRegex(ValueError, "countedApart"):
            lane_record.validate({**records[0], "countedApart": "yes"})

    def test_no_results_folder_writes_nothing(self):
        self.assertIsNone(lane_record.write("synthetic", "one", complete=False, environment={}))

    def test_a_record_the_schema_refuses_is_not_written(self):
        for fields, why in (({"complete": True}, "counts needs"),
                            ({"complete": True, "counts": {"passed": 1}}, "counts needs"),
                            ({"complete": False, "failures": [{"name": "a"}]}, "counts none failed"),
                            ({"complete": False, "artifacts": [{"kind": "log", "path": "../log"}]}, "leaves"),
                            ({"complete": False, "artifacts": [{"kind": "log", "path": "/tmp/log"}]}, "leaves")):
            with self.subTest(why=why), self.assertRaisesRegex(ValueError, why):
                lane_record.write("synthetic", "one", results=self.results, environment={}, **fields)
        self.assertFalse((self.results / lane_record.FOLDER).exists())

    def test_a_malformed_or_unknown_version_record_leaves_the_run_unmeasured_and_its_log_counted(self):
        path = self.write()
        record = json.loads(path.read_text())
        for content in ("{", "[]", json.dumps({**record, "schemaVersion": 2}), json.dumps({**record, "schemaVersion": True}),
                        json.dumps({**record, "counts": {**record["counts"], "passed": -1}}),
                        json.dumps({**record, "schema": "other"})):
            with self.subTest(content=content[:80]):
                path.write_text(content)
                found = lane_record.measure(UNITTEST, self.results)
                self.assertEqual((found.records, len(found.problems), found.counted), ([], 1, (3, 0)))
                self.assertEqual(cli.judge({}, 0, UNITTEST, results=self.results)[0], lane_results.UNMEASURED)
                # A failed command stays failed.
                self.assertEqual(cli.judge({}, 1, UNITTEST, results=self.results)[0], 1)

    def test_an_incomplete_record_never_passes_and_is_no_history_of_a_pass(self):
        lane_record.write("synthetic", "one", complete=False, incomplete_because="the device left",
                          results=self.results, environment={})
        status, unmeasured = cli.judge({}, 0, UNITTEST, results=self.results)
        self.assertEqual(status, lane_results.UNMEASURED)
        self.assertEqual(unmeasured, ["Unmeasured: one: its result record is incomplete: the device left"])
        # The reason reads as a project's own, which the merge queue quotes in a hold.
        self.assertEqual(lane_results.unmeasured_reasons("\n".join(unmeasured)), unmeasured)

    def test_an_incomplete_record_may_leave_its_counts_out(self):
        path = lane_record.write("synthetic", "one", complete=False, results=self.results, environment={})
        record = json.loads(path.read_text())
        del record["counts"]
        path.write_text(json.dumps(record))
        found = lane_record.measure("", self.results)
        self.assertEqual((found.counted, found.apart, found.own_failed), ((0, 0), {}, 0))
        self.assertEqual(cli.judge({}, 1, "", results=self.results)[0], 1)
        self.assertEqual(cli.judge({}, 0, PYTEST, results=self.results)[0], lane_results.UNMEASURED)

    def test_a_test_the_log_names_is_not_said_unmeasured_again_from_its_record(self):
        self.write(passed=0, unmeasured=2, unmeasured_tests=[{"name": "S/a()"}, {"name": "S/b()"}])
        line = "one: -[S/a()] : Test skipped - Unmeasured: busy"
        self.assertEqual(lane_record.measure(f"{line}\n", self.results).unmeasured,
                         [line, "Unmeasured: one: S/b(): no reason given"])

    def test_a_record_and_its_echoed_totals_count_once_beside_another_runners(self):
        for line in ("one: Executed 2 tests", "PASS one: Executed 2 tests in 3s", "Ran 2 tests in 0.1s"):
            with self.subTest(line=line):
                self.write(echoed=[line])
                self.assertEqual(lane_record.measure(f"{line}\n", self.results).counted, (2, 0))
                self.assertEqual(lane_record.measure(f"{line}\n{PYTEST}", self.results).counted, (7, 1))
        # Each echoed line is taken out once: the same words from another runner still count.
        self.write(echoed=["one: Executed 2 tests"])
        self.assertEqual(lane_record.measure("one: Executed 2 tests\n" * 2, self.results).counted, (4, 0))

    def test_an_echoed_failure_line_takes_the_log_tail_it_heads_with_it(self):
        head = "FAIL one: Executed 2 tests, 1 failed; log: /x.log"
        self.write(passed=1, failed=1, failures=[{"name": "Suite/testB"}], echoed=[head])
        text = f"{head}\n    Test run with 9 tests failed after 1s\n"
        self.assertEqual(lane_record.measure(text, self.results).counted, (2, 0))

    def test_a_record_for_the_whole_lane_reads_no_count_from_the_log(self):
        self.write(passed=4, skipped=1, whole_lane=True)
        for text in (XCODE, PYTEST, UNITTEST):
            with self.subTest(text=text):
                self.assertEqual(lane_record.measure(text, self.results).counted, (5, 1))

    def test_without_a_record_a_log_reads_as_before(self):
        for text, counted in ((XCODE, (5, 1)), (PYTEST, (5, 1)), (UNITTEST, (3, 0)), ("just a build", None)):
            with self.subTest(text=text):
                found = lane_record.measure(text, self.results)
                self.assertEqual((found.counted, found.residual, found.unmeasured), (counted, text, []))
                self.assertEqual(lane_report.record_counts(found), lane_report.counts(text))
                self.assertEqual(lane_record.measure(text).counted, counted)

    def test_a_record_counts_for_the_minimum_and_an_exact_count(self):
        self.write(passed=3)
        self.assertEqual(cli.judge({"minimumTests": 3, "exactTests": True}, 0, "", results=self.results), (0, []))
        with self.assertRaisesRegex(ValueError, "observed 3"):
            cli.judge({"minimumTests": 4}, 0, "", results=self.results)

    def test_a_series_the_record_states_needs_no_line_in_the_log(self):
        self.write(repeats=3)
        self.assertEqual(cli.judge({}, 0, "", ["--repeat", "3"], results=self.results), (0, []))
        self.assertEqual(cli.judge({}, 0, "", ["--repeat", "4"], results=self.results)[0], lane_results.UNMEASURED)

    def nest(self, run_log, ran_well=False, **record):
        """An outer lane's results, after a nested lane whose one record is **record and whose log is run_log."""
        inner, outer = self.results / "inner", self.results / "outer"
        inner.mkdir(exist_ok=True), outer.mkdir(exist_ok=True)
        if record:
            self.write(results=inner, **record)
        (self.results / "inner.log").write_text(run_log)
        parallel.hand_up(inner, "suites", {lane_record.RESULTS_VARIABLE: str(outer)},
                         logs={"": self.results / "inner.log"}, outcome_lines=lane_report.outcome_lines)
        if ran_well: lane_record.mark_passed(inner, outer / "suites")
        shutil.rmtree(inner)
        return outer

    def test_a_nested_lanes_whole_record_speaks_for_its_own_log_alone(self):
        outer = self.nest(PYTEST, passed=4, skipped=1, whole_lane=True)
        own = "========= 1000 passed in 9s =========\n"
        for text, counted in ((own, (1005, 1)), (own + PYTEST, (1005, 1)), (PYTEST + own, (1005, 1))):
            with self.subTest(text=text):
                self.assertEqual(lane_record.measure(text, outer).counted, counted)
        self.assertEqual(cli.judge({"minimumTests": 900}, 0, own, results=outer), (0, []))
        # One written straight into a subfolder, not handed up, blanks nothing either.
        self.write(results=self.results / "other/inner", passed=5, whole_lane=True)
        self.assertEqual(lane_record.measure(own, self.results / "other").counted, (1005, 0))

    def test_the_last_run_of_a_nested_lane_speaks_for_it(self):
        first, second = "shard-1: Executed 5 tests\nshard-1: -[A b] failed\n", "retry: Executed 10 tests\n"
        outer = self.nest(first, part="shard-1", passed=4, failed=1, failures=[{"name": "A/b"}],
                          echoed=["shard-1: Executed 5 tests"])
        (outer / "suites" / "evidence.log").write_text("kept")
        self.write("shard-2", results=outer / "suites", complete=False)
        self.nest(second, part="retry", passed=10, echoed=["retry: Executed 10 tests"])
        found = lane_record.measure(first + second, outer)
        self.assertEqual((found.counted, found.gaps, found.unmeasured, lane_report.recorded_tests(found)),
                         ((10, 0), [], [], []))
        self.assertEqual(lane_report.record_counts(found)["failed"], 0)
        self.assertEqual(cli.judge({}, 0, first + second, results=outer), (0, []))
        self.assertEqual((outer / "suites/evidence.log").read_text(), "kept")
        self.assertEqual(len(list((outer / "suites" / lane_record.FOLDER).glob("*.superseded-*.json"))), 2)
        # A last run that records nothing still supersedes the one before it, whose lines stay counted out.
        self.nest("")
        found = lane_record.measure(first + second + PYTEST, outer)
        self.assertEqual((found.records, found.counted, lane_report.record_counts(found)["ran"]), ([], (5, 1), 4))

    def test_a_passing_run_of_a_nested_lane_adds_to_the_next_runs(self):
        a, b, c = ("A: Executed 2 tests\n", "B: Executed 3 tests\n", "B: Executed 4 tests\n")
        for first in (dict(echoed=[a.strip()]), dict(whole_lane=True)):
            with self.subTest(first=first):
                shutil.rmtree(self.results / "outer", ignore_errors=True)
                outer = self.nest(a, ran_well=True, **first)
                # The same part again, after a run that passed: a selection of its own.
                self.nest(b, passed=3, echoed=[b.strip()])
                self.assertEqual(lane_record.measure(a + b, outer).counted, (5, 0))
                # The run that did not pass is retried: only the retry counts, beside the passing one.
                self.nest(c, ran_well=True, passed=4, echoed=[c.strip()])
                self.assertEqual(lane_record.measure(a + b + c, outer).counted, (6, 0))

    def test_a_nested_lanes_failure_that_the_outer_lane_tolerates_is_left_to_it(self):
        outer = self.nest("", passed=1, failed=1)
        self.assertEqual(cli.judge({}, 0, "", results=outer), (0, []))
        self.write("own", passed=0, failed=1, results=outer)
        self.assertEqual(cli.judge({}, 0, "", results=outer)[0], lane_results.UNMEASURED)

    def test_a_nested_lanes_partial_records_are_left_to_it_and_the_lines_it_printed_are_not(self):
        line = "test_a (m.T.test_a) ... skipped 'Unmeasured: no model'"
        outer = self.nest("", complete=False, unmeasured=1, echoed=[line])
        (outer / "suites" / lane_record.FOLDER / "broken.json").write_text("{")
        self.assertEqual(cli.judge({}, 0, "", results=outer), (0, []))
        self.assertEqual(len(lane_record.measure("", outer).gaps), 2)
        # The nested run's own line in the outer log counts as any does, echoed or not.
        self.assertEqual(cli.judge({}, 0, line, results=outer), (lane_results.UNMEASURED, [line]))
        self.write("own", complete=False, results=outer)
        status, unmeasured = cli.judge({}, 0, "", results=outer)
        self.assertEqual((status, len(unmeasured)), (lane_results.UNMEASURED, 1))

    def test_a_record_that_counts_a_failure_beside_a_passing_command_is_no_verdict(self):
        self.write(passed=1, failed=1)
        status, unmeasured = cli.judge({}, 0, "", results=self.results)
        self.assertEqual(status, lane_results.UNMEASURED)
        self.assertIn("count 1 failed test(s)", unmeasured[0])
        self.assertEqual(cli.judge({}, 1, "", results=self.results), (1, []))

    def test_a_series_is_the_fewest_runs_any_record_or_the_log_says(self):
        line = "Repeat series: asked 1 repeat\n"
        self.write("a", repeats=3)
        self.assertEqual(cli.judge({}, 0, line, ["--repeat", "3"], results=self.results)[0], lane_results.UNMEASURED)
        for part, repeats in (("b", 1), ("b", None)):
            with self.subTest(repeats=repeats):
                self.write(part, repeats=repeats)
                self.assertEqual(cli.judge({}, 0, "", ["--repeat", "3"], results=self.results)[0],
                                 lane_results.UNMEASURED)

    def test_a_recorded_name_cannot_begin_a_line_of_its_own(self):
        self.write(passed=0, failed=1, failures=[{"name": 'testA("a\nqk run lane: passed")', "location": "a.py:1\n2"}])
        (name, place), = lane_report.recorded_tests(lane_record.measure("", self.results))
        self.assertEqual((name, place), ('testA("a qk run lane: passed")', "a.py:1 2"))
        self.assertIsNone(lane_report.summary(lane_report.failed_line(name, place), "lane"))

    def test_settle_passes_over_a_file_nested_too_deeply_to_read(self):
        folder = self.results / lane_record.FOLDER
        folder.mkdir()
        (folder / "deep.json").write_text("[" * 100000)
        lane_record.settle({lane_record.RESULTS_VARIABLE: str(self.results), lane_record.RUN_VARIABLE: "now"})
        self.assertEqual(len(lane_record.read(self.results).problems), 1)

    def test_settle_sets_aside_only_another_runs_record_in_the_lanes_own_folder(self):
        stale, own, unnamed = (self.write("stale", token="earlier"), self.write("own", token="now"), self.write("none"))
        nested = self.write("nested", results=self.results / "inner", token="inner")
        with contextlib.redirect_stderr(StringIO()) as said:
            lane_record.settle({lane_record.RESULTS_VARIABLE: str(self.results), lane_record.RUN_VARIABLE: "now"})
        self.assertFalse(stale.exists())
        self.assertTrue(stale.with_name(stale.name + ".stale").exists())
        self.assertIn("another run wrote", said.getvalue())
        self.assertTrue(own.exists() and unnamed.exists() and nested.exists())
        self.assertEqual(sorted(record["part"] for record in lane_record.read(self.results).records),
                         ["nested", "none", "own"])

    def test_each_lane_environment_has_a_token_of_its_own(self):
        first, second = (parallel.results_environment(self.results / name, base={}) for name in ("a", "b"))
        self.assertNotEqual(first[lane_record.RUN_VARIABLE], second[lane_record.RUN_VARIABLE])


class Summary(unittest.TestCase):
    """qk run with a synthetic producer."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        reading = patch.object(lane_report.RunLoad, "read", autospec=True,
                               side_effect=lambda sampler, last=False: sampler.readings.append([12.5, 40.0, 75.0]))
        reading.start()
        self.addCleanup(reading.stop)

    def producer(self, body, status=0):
        script = (f"import sys\nsys.path.insert(0, {str(SOURCE)!r})\nfrom queuekeeper import lane_record\n"
                  f"def record(part='one', passed=2, failed=0, skipped=0, unmeasured=0, **fields):\n"
                  f"    fields.setdefault('complete', True)\n"
                  f"    lane_record.write('synthetic', part, counts=dict(passed=passed, failed=failed, skipped=skipped,"
                  f" unmeasured=unmeasured), **fields)\n{textwrap.dedent(body)}\nsys.exit({status})")
        return {"command": [sys.executable, "-c", script]}

    def qk(self, *arguments, **lanes):
        (self.root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "lanes": lanes}))
        stream = StringIO()
        with patch.object(cli, "refresh_policy", return_value="policy"), \
                patch.object(cli, "source_identity", return_value={}), \
                contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            status = cli.main(["--project", str(self.root), "run", "--here", *arguments])
        lines = stream.getvalue().splitlines()
        start = max(index for index, line in enumerate(lines) if line.startswith("qk run "))
        return status, lines[start:]

    def receipt(self, name="lane"):
        return json.loads((self.root / ".build/queuekeeper" / name / "source.json").read_text())

    def test_the_records_counts_and_failures_stand_whatever_the_runner_prints(self):
        said = []
        for words in ("PASS one: Executed 9 tests in 1s", "all good", "FAIL one: 7 broke"):
            body = f"""
                print({words!r})
                record(passed=1, failed=1, skipped=1, failures=[{{'name': 'Suite/testB', 'location': 'T.swift:3'}}],
                       echoed=[{words!r}])
            """
            status, lines = self.qk("lane", lane=self.producer(body, 1))
            self.assertEqual(status, 1)
            said.append([line for line in lines if line.startswith(("  tests:", "  failed:"))])
            self.assertEqual(self.receipt()["tests"], {"executed": 2, "skipped": 1})
        self.assertEqual(said, [["  tests: 1 passed, 1 failed, 1 skipped, 0 unmeasured",
                                 "  failed: Suite/testB at T.swift:3"]] * 3)

    def test_parts_with_selections_of_their_own_are_reported_and_kept_one_by_one(self):
        body = "record('phone', passed=3, counted_apart=True)\nrecord('pad', passed=1, skipped=2, counted_apart=True)"
        line = "phone 3 executed, 0 skipped; pad 1 executed, 2 skipped"
        parts = {"phone": {"executed": 3, "skipped": 0}, "pad": {"executed": 1, "skipped": 2}}
        # The records are read in the order of their file names.
        def shown(lines, start):
            (found,) = [said.removeprefix(start) for said in lines if said.startswith(start)]
            return sorted(found.split("; "))
        status, lines = self.qk("lane", lane=self.producer(body))
        self.assertEqual((status, shown(lines, "  by part: ")), (0, sorted(line.split("; "))))
        self.assertEqual(self.receipt()["tests"], {"executed": 4, "skipped": 2, "parts": parts})
        status, lines = self.qk("group", group={"parallel": ["own", "plain"], "jobs": 1}, own=self.producer(body),
                                plain=self.producer("record()"))
        self.assertEqual((status, shown(lines, "  by part of own: ")), (0, sorted(line.split("; "))))
        self.assertFalse(any("by part of plain" in said for said in lines))
        receipts = self.receipt("group")["lanes"]
        self.assertEqual((receipts["own"]["testsByPart"], "testsByPart" in receipts["plain"]), (parts, False))

    def test_a_nested_lane_hands_up_retries_and_selections_apart(self):
        for statuses, ran in (((0, 0), 4), ((1, 0), 2), ((0, 1), 4), ((1, 1), 2)):
            with self.subTest(statuses=statuses), tempfile.TemporaryDirectory() as outer:
                with patch.dict(os.environ, {lane_record.RESULTS_VARIABLE: outer}):
                    for status in statuses: self.qk("lane", lane=self.producer("record()", status))
                self.assertEqual(lane_record.measure("", outer).counted, (ran, 0))

    def test_an_interrupted_producer_is_unmeasured_and_says_which_part(self):
        body = """
            record('one')
            lane_record.write('synthetic', 'two', complete=False)
        """
        status, lines = self.qk("lane", lane=self.producer(body))
        self.assertEqual(status, lane_results.UNMEASURED)
        self.assertIn("  tests: 2 passed, 0 failed, 0 skipped, 0 unmeasured", lines)
        self.assertIn("  incomplete evidence: two: its result record is incomplete: its producer did not finish it", lines)

    def test_a_record_left_from_an_earlier_run_is_not_this_runs(self):
        self.qk("lane", lane=self.producer("record()"))
        status, lines = self.qk("lane", lane=self.producer("print('Ran 1 test in 0.1s\\n\\nOK')"))
        self.assertEqual(status, 0)
        self.assertIn("  tests: 1 passed, 0 failed, 0 skipped, 0 unmeasured", lines)

    def test_a_group_reads_each_lanes_records_as_its_own_and_fills_in_the_others(self):
        group = {"parallel": ["recorded", "logged", "stale"], "jobs": 1}
        status, lines = self.qk(
            "group", group=group,
            recorded=self.producer("print('one: Executed 2 tests')\nrecord(echoed=['one: Executed 2 tests'])"),
            logged=self.producer(f"print({UNITTEST!r})"),
            # A producer that was given another run's token writes what this lane leaves out.
            stale=self.producer("import os\nos.environ[lane_record.RUN_VARIABLE] = 'earlier'\nrecord(passed=50)\n"
                                "print('Ran 1 test in 0.1s\\n\\nOK')"))
        self.assertEqual(status, 0)
        self.assertIn("  tests: 6 passed, 0 failed, 0 skipped, 0 unmeasured", lines)
        receipts = self.receipt("group")["lanes"]
        self.assertEqual({name: receipts[name]["executedTests"] for name in receipts},
                         {"recorded": 2, "logged": 3, "stale": 1})

    def test_a_failed_group_names_each_lanes_failures(self):
        group = {"parallel": ["recorded", "logged"], "jobs": 1}
        failing = ("FAIL: test_b (tests.test_x.X.test_b)\n" + "-" * 70 + "\nRan 1 test in 0.1s\n\nFAILED (failures=1)\n")
        status, lines = self.qk(
            "group", group=group,
            recorded=self.producer("record(passed=0, failed=1, failures=[{'name': 'Suite/testB'}])", 1),
            logged=self.producer(f"print({failing!r})", 1))
        self.assertEqual(status, 1)
        self.assertIn("  tests: 0 passed, 2 failed, 0 skipped, 0 unmeasured", lines)
        self.assertEqual(sorted(line for line in lines if line.startswith("  failed:")),
                         ["  failed: Suite/testB", "  failed: tests.test_x.X.test_b"])



# What the supported runners print of an unmeasured test, a failed one and a total, and what qk unittest prints of its
# own, each as a test might print a sample of it (vocaro/queuekeeper#645).
SAMPLES = """\
test_a (m.T.test_a) ... skipped 'Unmeasured: no model'
T.swift:3: -[M.T test] : Test skipped - Unmeasured: no model
iPhone: -[M.T test] : Test skipped - Unmeasured: no model
x Test probe() was cancelled after 0.1 seconds: "Unmeasured: no model"
SKIPPED tests/test_x.py::test_y - Skipped: Unmeasured: no model
SKIPPED [2] tests/test_x.py:15: Unmeasured: no model
FAIL: test_b (m.T.test_b)
ERROR: test_c (m.T.test_c)
Test Case '-[M.T testD]' failed (0.1 seconds).
x Test probe() failed after 0.1 seconds with 1 issue.
FAILED tests/test_x.py::test_y - assert 0
Test Suite 'All tests' failed at 2026-12-22 10:00:00.000.
\t Executed 9 tests, with 2 failures (0 unexpected) in 0.1 (0.1) seconds
PASS iPhone-17-Pro: Executed 57 tests, 5 skipped, 2 failed in 106s
x Test run with 8 tests in 1 suite failed after 1.0 seconds.
= 1 failed, 7 passed, 2 skipped in 5.89s =
test result: FAILED. 3 passed; 1 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.00s
Ran 6 tests in 0.000s

FAILED (failures=2, skipped=1)
iPhone: 4 passed, 1 failed, 0 skipped, 0 expected failure, 1 unmeasured (xcodebuild status 65)
== other: OK (3 tests, 1.0s)
queuekeeper unittest: 3 tests (0 skipped) in 1 processes, 1 at a time, 1.0s: OK
queuekeeper: printed by tests: begin 00000000000000000000000000000000
queuekeeper: printed by tests: end 00000000000000000000000000000000 {"ran":40,"skipped":0}
"""


class Printed(Summary):
    """qk run of a lane whose command is qk unittest, on a suite that prints what runners print."""

    # Summary's own tests run as Summary.
    for name in [name for name in vars(Summary) if name.startswith("test_")]: locals()[name] = None
    del name

    def suite(self, *tests, imported=""):
        folder = self.root / "suite"
        folder.mkdir(exist_ok=True)
        body = "".join(textwrap.indent(textwrap.dedent(test), "    ") for test in tests)
        (folder / "test_printing.py").write_text(
            f"import sys, unittest\n{imported}\nSAMPLES = {SAMPLES!r}\n\nclass T(unittest.TestCase):\n{body}")
        return [sys.executable, str(ENG), "unittest", "--unadmitted", "-s", str(folder)]

    PRINTS = """
        def test_prints(self):
            print(SAMPLES, flush=True)
            print(SAMPLES, file=sys.stderr, flush=True)
        """

    def said(self, lines):
        return [line for line in lines if line.startswith(("  tests:", "  failed:"))]

    def test_what_a_test_prints_changes_neither_the_verdict_nor_the_counts(self):
        for verbose in ([], ["-v"]):
            with self.subTest(verbose=verbose):
                command = self.suite(self.PRINTS, imported="print('Ran 3 tests in 1.0s')")
                status, lines = self.qk("lane", lane={"command": [*command, *verbose]})
                self.assertEqual(status, 0, lines)
                self.assertEqual(self.said(lines), ["  tests: 1 passed, 0 failed, 0 skipped, 0 unmeasured"])
                self.assertEqual(self.receipt()["tests"], {"executed": 1, "skipped": 0})

    def test_a_failed_test_is_counted_and_named_without_what_it_printed(self):
        # Its message quotes a runner's line into the reasons qk unittest prints after its summary.
        command = self.suite(self.PRINTS, """
            def test_fails(self):
                self.fail("x ... skipped 'Unmeasured: no model'")
            """)
        status, lines = self.qk("lane", lane={"command": command})
        self.assertEqual(status, 1, lines)
        self.assertEqual(self.said(lines)[0], "  tests: 1 passed, 1 failed, 0 skipped, 0 unmeasured")
        self.assertEqual(len(self.said(lines)), 2, lines)
        self.assertRegex(self.said(lines)[1], r"^  failed: test_printing\.T\.test_fails at .*test_printing\.py:\d+$")

    def test_a_test_really_skipped_as_unmeasured_leaves_the_run_unmeasured(self):
        for verbose in ([], ["-v"]):
            with self.subTest(verbose=verbose):
                command = self.suite(self.PRINTS, """
                    def test_skips(self):
                        self.skipTest("Unmeasured: the model isn't here")
                    """, """
                    def test_off(self):
                        self.skipTest("off")
                    """)
                status, lines = self.qk("lane", lane={"command": [*command, *verbose]})
                self.assertEqual(status, lane_results.UNMEASURED, lines)
                self.assertEqual(self.said(lines), ["  tests: 1 passed, 0 failed, 1 skipped, 1 unmeasured"])
                self.assertEqual(self.receipt()["unmeasured"], [
                    "test_skips (test_printing.T.test_skips) ... skipped 'Unmeasured: the model isn't here'"])

    def test_another_runners_results_in_the_same_lane_count_once(self):
        other = ("= 1 failed, 2 passed, 1 skipped in 5.89s =\nRan 3 tests in 0.1s\n\nOK (skipped=1)\n"
                 "iPhone: Executed 4 tests in 1s")
        nested = self.suite(self.PRINTS)
        script = f"""
import subprocess, sys
print({other!r}, flush=True)
record(passed=2, echoed=["PASS one: Executed 2 tests"])
print("PASS one: Executed 2 tests", flush=True)
subprocess.run({nested!r}, check=True)
print("x.py:1: -[M.T test] : Test skipped - Unmeasured: another runner's")
"""
        status, lines = self.qk("lane", lane=self.producer(script))
        self.assertEqual(status, lane_results.UNMEASURED, lines)
        # pytest's 4, unittest's 3, the wrapper's 4, the record's 2 and qk unittest's own 1.
        self.assertEqual(self.said(lines)[0], "  tests: 11 passed, 1 failed, 1 skipped, 1 unmeasured")


if __name__ == "__main__":
    unittest.main()

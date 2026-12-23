"""The contract each producer of lane-result records keeps (queuekeeper.lane_record; the developer guide's "The
lane-result record"), for its own suite to run:

    class SimulatorRecords(lane_record_contract.ProducerContract, unittest.TestCase):
        def produce(self, scenario, results, say):
            ...run the producer on stand-ins for scenario...

produce gives the producer each part and test of the scenario, with os.environ naming the results folder and the run
as a lane does, and passes every line the producer prints to say. A part in scenario.unfinished stops after its listed
tests, as a killed or stopped run does: the producer gets no end of it. A part in scenario.cleanup runs all its
tests, and then what the producer does to clean up after it fails: each outcome still counts once.
"""
import contextlib
from io import StringIO
import os
from pathlib import Path
import tempfile
from typing import NamedTuple
from unittest.mock import patch

from queuekeeper import cli, lane_record, lane_results

USES = ()


class Scenario(NamedTuple):
    name: str
    parts: dict                  # part (a device, a shard) -> [(test, outcome)], outcome of lane_record.OUTCOMES
    unfinished: tuple = ()       # parts that are stopped after their listed tests
    repeats: int = 1             # the runs of a --repeat series, each running every part's tests
    cleanup: tuple = ()          # parts whose cleanup fails after their tests

    @property
    def status(self):
        """The status the command running the producer exits with."""
        return 1 if any(outcome == "failed" for tests in self.parts.values() for _, outcome in tests) else 0

    def expected(self, outcome):
        return self.repeats * sum(found == outcome for part, tests in self.parts.items() if part not in self.unfinished
                                  for _, found in tests)


SCENARIOS = (
    Scenario("passing", {"one": [("Suite/testA", "passed"), ("Suite/testB", "passed")]}),
    Scenario("failing", {"one": [("Suite/testA", "passed"), ("Suite/testB", "failed")]}),
    Scenario("skipped", {"one": [("Suite/testA", "passed"), ("Suite/testB", "skipped")]}),
    Scenario("all skipped", {"one": [("Suite/testA", "skipped")]}),
    Scenario("unmeasured", {"one": [("Suite/testA", "passed"), ("Suite/testB", "unmeasured")]}),
    Scenario("interrupted", {"one": [("Suite/testA", "passed")]}, ("one",)),
    Scenario("two parts", {"one": [("Suite/testA", "passed"), ("Suite/testB", "passed")],
                           "two": [("Suite/testA", "passed"), ("Suite/testB", "failed")]}),
    Scenario("one part of two interrupted", {"one": [("Suite/testA", "passed")], "two": [("Suite/testA", "passed")]},
             ("two",)),
    Scenario("cleanup failed", {"one": [("Suite/testA", "passed"), ("Suite/testB", "passed")]}, cleanup=("one",)),
)


SERIES = Scenario("series", {"one": [("Suite/testA", "passed"), ("Suite/testB", "skipped")],
                             "two": [("Suite/testA", "passed")]}, repeats=3)


class ProducerContract:
    """Mix in before unittest.TestCase and give produce. A producer that runs no `--repeat` series sets series to
    False."""
    series = True

    def produce(self, scenario, results, say):
        raise NotImplementedError

    def produced(self, scenario):
        """(the results folder, what the producer printed, its run's token)."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        results, token, said = Path(temporary.name).resolve() / "results", lane_record.run_token(), []
        results.mkdir()
        with patch.dict(os.environ, {lane_record.RESULTS_VARIABLE: str(results), lane_record.RUN_VARIABLE: token}):
            self.produce(scenario, results, lambda *lines: said.extend(str(line) for line in lines))
        return results, "".join(f"{line}\n" for line in said), token

    def test_records_are_whole_and_of_this_run(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario.name):
                results, _, token = self.produced(scenario)
                records, problems = lane_record.read(results)
                self.assertEqual(problems, [])
                self.assertTrue(records, "the producer wrote no record")
                self.assertEqual({record["run"] for record in records}, {token},
                                 "a record must keep the run's token, from the environment the producer was given")
                self.assertEqual(len({(record["producer"], record["part"]) for record in records}), len(records))
                for record in records:
                    for artifact in record.get("artifacts", []):
                        self.assertTrue((results / artifact["path"]).exists(), f"no artifact at {artifact['path']}")

    def test_every_finished_test_is_counted_once_and_its_echo_adds_nothing(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario.name):
                results, printed, _ = self.produced(scenario)
                found, alone = lane_record.measure(printed, results), lane_record.measure("", results)
                for outcome in lane_record.OUTCOMES:
                    least = scenario.expected(outcome)
                    if scenario.unfinished: self.assertGreaterEqual(found.totals[outcome], least, outcome)
                    else: self.assertEqual(found.totals[outcome], least, outcome)
                self.assertEqual(found.counted, alone.counted,
                                 "the printed lines added to the records' counts: list each line that states a count "
                                 "or an outcome in the record's echoed")
                self.assertIsNone(lane_results.counted(found.residual))

    def test_a_series_counts_every_run_and_says_how_many(self):
        if not self.series: self.skipTest("this producer runs no series")
        results, printed, _ = self.produced(SERIES)
        found = lane_record.measure(printed, results)
        self.assertEqual(found.totals, {outcome: SERIES.expected(outcome) for outcome in lane_record.OUTCOMES})
        self.assertEqual({record.get("repeats") for record in found.records}, {SERIES.repeats},
                         "each record of a series states the runs it covers")
        self.assertEqual(found.counted, lane_record.measure("", results).counted)

    def test_each_failed_test_is_named(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario.name):
                results, printed, _ = self.produced(scenario)
                records = lane_record.measure(printed, results).records
                named = [failure["name"] for record in records for failure in record.get("failures", [])]
                self.assertEqual(len(named), scenario.expected("failed"), named)

    def test_an_unfinished_or_unmeasured_part_never_passes(self):
        # judge prints the unmeasured tests it finds, and the gate that runs this reads its own log for such lines.
        self.enterContext(contextlib.redirect_stdout(StringIO()))
        self.enterContext(contextlib.redirect_stderr(StringIO()))
        for scenario in SCENARIOS:
            with self.subTest(scenario.name):
                results, printed, _ = self.produced(scenario)
                found = lane_record.measure(printed, results)
                self.assertEqual([record["part"] for record in found.records if not record["complete"]],
                                 list(scenario.unfinished))
                if scenario.unfinished or scenario.expected("unmeasured"):
                    self.assertTrue(found.unmeasured)
                    self.assertEqual(cli.judge({}, 0, printed, results=results)[0], lane_results.UNMEASURED)
                elif scenario.name == "all skipped":
                    with self.assertRaises(ValueError): cli.judge({}, 0, printed, results=results)
                else:
                    self.assertEqual(cli.judge({}, scenario.status, printed, results=results), (scenario.status, []))

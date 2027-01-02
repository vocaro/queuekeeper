"""The merge queue against real Git repositories: flaky tests and their reruns."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper import agent_logs, agent_results, config as configuration, events, merge_queue as mq
import host_isolation

from test_support.queue import Fixture, run
from test_support.queue_parts import installed_qk_refuses

shard_by = "class"


# A fixture suite for an qk unittest gate: test_sometimes fails on each run whose letter in PLAN is F, counting its
# runs in RUNS, and imports fixturelib.helper, which imports fixturelib.deeper.
FLAKY_MODULE = """import pathlib, sys, unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src/python"))
from fixturelib import helper

RUNS, PLAN = pathlib.Path({runs!r}), pathlib.Path({plan!r})


class Flaky(unittest.TestCase):
    def test_sometimes(self):
        done = len(RUNS.read_text()) if RUNS.exists() else 0
        RUNS.write_text("x" * (done + 1))
        plan = PLAN.read_text() if PLAN.exists() else ""
        self.assertNotEqual(plan[done:done + 1], "F", f"run {{done + 1}} fails, as planned")

    def test_steady(self):
        self.assertEqual(helper.VALUE, 1)
"""


# A word check of docs/, whose failure names each PATH:LINE, as a project's own preflight check's does.
WORDS_MODULE = """import pathlib, unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class Words(unittest.TestCase):
    def test_spelling(self):
        found = [f"{path.relative_to(ROOT)}:{number}: misspelling wrongword"
                 for path in sorted((ROOT / "docs").rglob("*.md"))
                 for number, line in enumerate(path.read_text().splitlines(), 1) if "wrongword" in line]
        self.assertEqual(found, [], "\\n".join(found))
"""


class RejectionFacts(Fixture):
    """What a rejection adds about the failing lane's load and tests, and what it leaves alone (#273)."""
    def test_a_rejection_of_a_lane_that_names_no_tests_says_it_cannot_tell(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        self.status.write_text("1")
        # The positive control of sampled_while_running: the rejected lane's end is read once, sampling or not.
        with self.sampled_while_running() as finish, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        finish.assert_called_once()
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed")
        self.assertIn("the one-minute load was highest 3", entry["why"])
        # The gate's own summary is read when there is no qk unittest summary, and it names no test (#83).
        self.assertIn("Which tests failed could not be determined (gate's summary names no failed test; its tests: no "
                      "test counts in its log), so whether this entry changes their files is unknown", entry["why"])
        self.assertNotIn("changes no file", entry["why"])
        self.assertIn("could not be determined", mq.describe(entry))

    @contextlib.contextmanager
    def sampled_while_running(self):
        """The lane's load sampled while it runs, as a lane longer than BUSY_SAMPLE is (or one a sleep or a clock step
        stretches past it), and the end-of-lane reading a rejection adds watched apart from it: such a sampling is no
        reading of the lane's end (#358). Yields the watched LoadSampler.finish."""
        with patch.object(mq, "BUSY_SAMPLE", 0.01), \
                patch.object(mq.LoadSampler, "finish", autospec=True, side_effect=mq.LoadSampler.finish) as finish:
            yield finish

    def test_a_gate_that_passes_reads_no_end_of_lane_load_and_names_none(self):
        # The negative control: at a passing lane's end nothing is read, and the entry has no reason at all.
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.sampled_while_running() as finish, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        finish.assert_not_called()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertNotIn("why", self.state(identifier))

    def test_a_lane_with_no_verdict_reads_no_load_and_blames_no_commit(self):
        # A run left unmeasured comes back at the limit without load sampled for attributing a test failure.
        self.commit("a", "a")
        [identifier] = self.add("a")
        self.status.write_text(str(mq.lane_results.UNMEASURED))
        with self.sampled_while_running() as finish, contextlib.redirect_stdout(io.StringIO()): self.work()
        finish.assert_not_called()
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed")
        self.assertTrue(entry["noVerdict"])
        self.assertNotIn("While gate ran", entry.get("why", ""))


class SummaryFacts(Fixture):
    """A rejection of a lane whose log has no qk unittest summary names the failed tests from the summary qk run ends
    with, and compares the Swift or Python files they failed in with the entry's (vocaro/queuekeeper#83)."""
    CELLS = '"testCellsTheReaderGoesToHaveTheirHighlightAndSelection"'
    RANGES = '"testHighlightsOnCellRangesReachOnlyTheirCells"'
    # Swift Testing's lines for two failed tests, as ExampleLibrary's gate printed them on 2026-11-11.
    SWIFT = (f"✘ Test {CELLS} recorded an issue at TableScrolledCellTests.swift:298:9: Expectation failed: cells\n"
             f"✘ Test {CELLS} failed after 0.200 seconds with 1 issue.\n"
             f"✘ Test {RANGES} recorded an issue at TableCoverageInteractionTests.swift:749:9: Expectation failed\n"
             f"✘ Test {RANGES} failed after 0.100 seconds with 1 issue.\n"
             "✘ Test run with 30 tests in 4 suites failed after 1.000 seconds with 2 issues.\n")
    CELLS_FILE = "Tests/ExampleLibraryTests/TableScrolledCellTests.swift"
    NAMED = (f"{CELLS} at TableScrolledCellTests.swift:298, {RANGES} at TableCoverageInteractionTests.swift:749")
    PYTEST_FILE = "pipeline/tests/test_warm_push.py"
    PYTEST_NAME = "test_a_push_is_one_heavy_job_beside_other_admitted_work"
    PYTEST = ("  ✗ pytest                                         569s\n"
              f"      ____________ {PYTEST_NAME} ____________\n"
              "      E           AssertionError: Previous HEAD position was not preserved\n"
              "      tests/test_warm_push.py:606: AssertionError\n"
              "      ========= 1 failed, 24 passed in 569s =========\n")

    def setUp(self):
        super().setUp()
        for path in (self.CELLS_FILE, "Tests/ExampleLibraryTests/TableCoverageInteractionTests.swift", self.PYTEST_FILE):
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text("import Testing\n" if path.endswith(".swift") else "# pytest fixture\n")
        run(self.repo, "git", "add", ".")
        run(self.repo, "git", "commit", "-qm", "Add the tests")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def rejected(self, printed, path, content="changed\n", status=1):
        """The why of one entry that commits content to path, whose gate prints printed and exits status."""
        Path(f"{self.status}.screen").write_text(printed)
        self.status.write_text(str(status))
        self.commit(path, "branch", content)
        [identifier] = self.add("branch")
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed")
        return entry["why"]

    def test_an_entry_that_changes_the_file_a_swift_test_failed_in_is_told_so(self):
        why = self.rejected(self.SWIFT, self.CELLS_FILE, "import Testing\n// changed\n")
        self.assertIn(f"This entry changes {self.CELLS_FILE}, a file of the failed tests {self.NAMED}", why)
        self.assertNotIn("could not be determined", why)
        self.assertNotIn("cannot be placed", why)

    def test_an_entry_that_changes_no_such_file_is_told_that_and_what_was_compared(self):
        why = self.rejected(self.SWIFT, "Sources/Reader.swift", "let reader = 1\n")
        self.assertIn(f"This entry changes no file of the failed tests {self.NAMED}: only the files they failed in are "
                      "compared, not the code they test", why)
        self.assertNotIn("A kept passing run", why)

    def test_a_send_back_compares_the_failed_toolkit_with_the_kept_pass_at_main(self):
        (self.repo / ".gitignore").write_text(".build/\n")
        run(self.repo, "git", "add", ".gitignore")
        run(self.repo, "git", "commit", "-qm", "Ignore lane artifacts")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        base = run(self.repo, "git", "rev-parse", "origin/main")
        earlier = "a" * 40
        kept = {"project": {"revision": base, "workingChangesSHA256": mq.remote.CLEAN},
                "toolkit": {"revision": earlier, "workingChangesSHA256": mq.remote.CLEAN},
                "outcome": "passed", "ranOn": mq.remote.HERE}
        self.assertIsNotNone(mq.remote.keep_here(self.repo, "gate", kept, 0))
        why = self.rejected(self.SWIFT, "Sources/Reader.swift", "let reader = 1\n")
        revision = run(os.environ["QUEUEKEEPER_ROOT"], "git", "rev-parse", "HEAD")
        self.assertIn(f"Queuekeeper revision for the failed lane: {revision}. A kept passing run of gate "
                      f"on origin/main at {base[:12]} used {earlier}.", why)

    def test_a_send_back_prefers_the_exact_configured_queue_lane_over_a_later_manual_pass(self):
        earlier, manual = "a" * 40, "b" * 40
        lane = "checks"
        config = self.config()
        config["lanes"][lane] = config["lanes"].pop("gate")
        config.setdefault("queue", {})["lanes"] = [lane]
        self.publish(config)
        self.commit(".gitignore", "baseline", ".build/\n")
        [identifier] = self.add("baseline")
        with patch.object(mq, "gate_toolkit", return_value=earlier), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        entry = self.state(identifier)
        base = entry["landedTip"]
        self.assertEqual(entry["gateExecution"], {lane: {"testedRevision": base, "toolkitRevision": earlier}})
        kept = {"project": {"revision": base, "workingChangesSHA256": mq.remote.CLEAN},
                "toolkit": {"revision": manual, "workingChangesSHA256": mq.remote.CLEAN},
                "outcome": "passed", "ranOn": mq.remote.HERE}
        self.assertIsNotNone(mq.remote.keep_here(self.repo, lane, kept, 0))
        why = self.rejected(self.SWIFT, "Sources/Reader.swift", "let reader = 1\n")
        self.assertIn(f"The passing queue gate on origin/main at {base[:12]} used {earlier}.", why)
        self.assertNotIn(manual, why)

        runner = mq.Worker(mq.Queue(self.repo))
        runner.failed_lane, runner.failed_toolkit = lane, earlier
        self.assertEqual(runner.toolkit_comparison(base), "")
        # A carried verdict can land a different commit from the one it tested.
        entry["gateExecution"][lane]["testedRevision"] = "c" * 40
        runner.queue.note_landed([entry], gateExecution=entry["gateExecution"])
        self.assertIn(f"A kept passing run of {lane} on origin/main at {base[:12]} used {manual}.",
                      runner.toolkit_comparison(base))

    def test_a_batch_with_untouched_failed_tests_holds_when_main_fails_at_the_new_toolkit(self):
        earlier, newer = "a" * 40, "b" * 40
        self.commit(".gitignore", "baseline", ".build/\n")
        [baseline] = self.add("baseline")
        with patch.object(mq, "gate_toolkit", return_value=earlier), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        base = self.state(baseline)["landedTip"]
        self.commit("a", "a")
        self.commit("b", "b")
        entries = self.add("a", "b")
        Path(f"{self.status}.screen").write_text(self.SWIFT)
        self.status.write_text("1")
        before = self.gates()
        with patch.object(mq, "gate_toolkit", return_value=newer), contextlib.redirect_stdout(io.StringIO()):
            self.work()
        self.assertEqual(self.gates() - before, 2)
        self.assertEqual([self.state(entry)["state"] for entry in entries], ["queued", "queued"])
        held = mq.Queue(self.repo).held()
        self.assertIn(f"fails the same tests on origin/main at {base[:12]} without any entry", held)
        self.assertIn(f"changed from {earlier} to {newer}", held)
        self.assertIn("toolkit-main", held)

    def test_a_file_named_twice_in_the_repository_is_not_guessed(self):
        # A second file of the same name leaves the bare name the summary gives two places.
        why = self.rejected(self.SWIFT, "Tests/Other/TableScrolledCellTests.swift", "import Testing\n")
        self.assertIn(f"{self.NAMED} failed. The file of {self.CELLS} at TableScrolledCellTests.swift:298 cannot be "
                      "placed in the repository, so whether this entry changes their files is unknown", why)
        self.assertNotIn("changes no file", why)

    def test_a_test_named_with_no_file_is_said_to_have_none_to_compare(self):
        printed = self.SWIFT + '✘ Test "testAlone" failed after 0.100 seconds with 1 issue.\n'
        why = self.rejected(printed, self.CELLS_FILE, "import Testing\n// changed\n")
        self.assertIn(f"This entry changes {self.CELLS_FILE}, a file of the failed tests {self.NAMED}", why)
        self.assertIn('No Swift or Python file is named for "testAlone", so whether this entry changes '
                      "their files is unknown", why)

    def test_a_nested_pytest_report_without_a_short_summary_names_the_test_and_its_file(self):
        why = self.rejected(self.PYTEST, "elsewhere")
        self.assertIn(f"This entry changes no file of the failed tests {self.PYTEST_NAME} at "
                      "tests/test_warm_push.py:606", why)
        self.assertNotIn("could not be determined", why)

    def test_a_pytest_short_summary_can_name_the_changed_file_without_a_line_number(self):
        node = f"{self.PYTEST_FILE}::{self.PYTEST_NAME}"
        why = self.rejected(f"FAILED {node} - AssertionError: no\n========= 1 failed in 1s =========\n",
                            self.PYTEST_FILE)
        self.assertIn(f"This entry changes {self.PYTEST_FILE}, a file of the failed tests {node}", why)

    def test_a_pytest_node_id_names_the_test_file_even_if_the_assertion_is_in_a_helper(self):
        node = f"{self.PYTEST_FILE}::{self.PYTEST_NAME}"
        printed = (f"____________ {self.PYTEST_NAME} ____________\n"
                   "tests/helpers.py:90: AssertionError\n"
                   "=========== short test summary info ===========\n"
                   f"FAILED {node} - AssertionError: no\n"
                   "========= 1 failed in 1s =========\n")
        why = self.rejected(printed, self.PYTEST_FILE)
        self.assertIn(f"This entry changes {self.PYTEST_FILE}, a file of the failed tests {node} at "
                      "tests/helpers.py:90", why)

    def test_a_failed_lane_whose_summary_names_no_test_says_so(self):
        # As in historical issue 406: devices failed, yet the counts the gate read say none did.
        printed = "Executed 9831 tests, with 0 failures (0 unexpected) in 100.0 (100.1) seconds\n"
        why = self.rejected(printed, "Sources/Reader.swift", "let reader = 1\n", status=65)
        self.assertIn("Which tests failed could not be determined (gate's summary names no failed test; its tests: "
                      "9831 passed, 0 failed", why)
        self.assertNotIn("qk unittest summary", why)

    # What the gate of vocaro/queuekeeper#718 printed: a group within the project's own gate script, one of whose lanes
    # ran too few tests, and the counts of tests that all passed.
    SHORT = ("gate-python executed 414 tests, 1 fewer than the 415 its last passing whole run on mac-b executed at "
             "2d61e87fb84c (gate-suites.json). Since that run main took 2 commits (b0837346aafc Draw, a6a4030dc1e1 Keep), "
             "none of which says Tests-Removed: gate-python. If tests were removed on purpose, add the trailer "
             "`Tests-Removed: gate-python` to a commit after 2d61e87fb84c; otherwise find what stopped running")
    PASSED = "Executed 1664 tests, with 0 failures (0 unexpected) in 100.0 (100.1) seconds\n"

    def test_a_group_within_a_gate_script_that_ran_too_few_tests_is_said_with_its_count_and_remedy(self):
        why = self.rejected(f"queuekeeper: gate-suites: {self.SHORT}\n{self.PASSED}", "Sources/Reader.swift")
        self.assertIn("gate's summary names no failed test (its tests: 1664 passed, 0 failed", why)
        self.assertIn(f"but the lane ran too few tests: {self.SHORT}", why)
        self.assertNotIn("could not be determined", why)

    def test_a_failed_test_is_still_named_beside_a_count_that_is_short(self):
        why = self.rejected(f"queuekeeper: gate-suites: {self.SHORT}\n{self.SWIFT}", self.CELLS_FILE,
                            "import Testing\n// changed\n")
        self.assertIn(f"This entry changes {self.CELLS_FILE}, a file of the failed tests {self.NAMED}. The lane also ran "
                      f"too few tests: {self.SHORT}", why)

    def test_a_fall_that_a_trailer_explains_is_not_given_as_the_reason(self):
        excused = self.SHORT.split(". Since")[0] + ", which a commit since says with Tests-Removed: gate-python"
        why = self.rejected(f"queuekeeper: gate-suites: {excused}\n{self.PASSED}", "Sources/Reader.swift")
        self.assertIn("Which tests failed could not be determined (gate's summary names no failed test", why)
        self.assertNotIn("too few tests", why)

    def test_short_counts_reads_each_refusal_once_and_none_that_a_test_printed(self):
        other = "Expected at least 5 executed tests; observed 3"
        printed = self.SHORT.replace("gate-python", "unit")
        log = (f"queuekeeper: {self.SHORT}\n== core.test_a: OK (1 tests, 0.1s)\nqueuekeeper: {printed}\n"
               "queuekeeper unittest: 1 tests (0 skipped) in 1 processes, 1 at a time, 0.1s: OK\n"
               f"queuekeeper: {other}\n  why: {self.SHORT}\n    {printed}\n")
        self.assertEqual(mq.short_counts(log), [self.SHORT, other])

    def test_a_gate_whose_qk_run_a_signal_ends_gives_no_verdict_and_runs_again(self):
        # vocaro/queuekeeper#373: a gate at a one-minute load of 930 gave the test above's entry the why of a log with
        # no summary at all, as a qk run that a signal ends leaves, and sent it back. Here the first run's lane stops
        # its qk run as such a signal would; the queue runs the gate again, and the second run's summary is read.
        signaled = self.base / "signaled"
        lane = ("import os, pathlib, signal, sys, time\n"
                "print('Executed 9831 tests, with 0 failures (0 unexpected) in 100.0 (100.1) seconds', flush=True)\n"
                f"signaled = pathlib.Path({str(signaled)!r})\n"
                "if not signaled.exists():\n"
                "    signaled.touch()\n"
                "    os.kill(os.getppid(), signal.SIGTERM)\n"
                "    time.sleep(60)\n"
                "sys.exit(65)\n")
        why = self.rejected("", "lane.py", lane, status=0)
        self.assertTrue(signaled.exists())
        self.assertIn("Which tests failed could not be determined (gate's summary names no failed test; its tests: "
                      "9831 passed, 0 failed", why)

    def test_placed_file_takes_a_bare_name_a_path_or_an_absolute_path_and_never_guesses(self):
        files = {"Tests/A/Cells.swift", "Tests/B/Ranges.swift", "Tests/B/Twice.swift", "Tests/C/Twice.swift"}
        for path, expected in (("Cells.swift", "Tests/A/Cells.swift"), ("A/Cells.swift", "Tests/A/Cells.swift"),
                               ("./Tests/A/Cells.swift", "Tests/A/Cells.swift"),
                               ("/Users/someone/ExampleLibrary/Tests/B/Ranges.swift", "Tests/B/Ranges.swift"),
                               ("Twice.swift", None), ("Missing.swift", None), ("ells.swift", None)):
            with self.subTest(path=path):
                self.assertEqual(mq.placed_file(path, files), expected)


class LoadReadings(unittest.TestCase):
    """load_of, load_words and LoadSampler alone (#273)."""
    def test_load_of_reads_the_farm_mac_there_and_this_mac_here(self):
        there = {"load": 12.5, "busyLimit": 75.0}
        with patch.object(mq.remote, "reading_there", return_value=(there, 40.0)) as asked:
            self.assertEqual(mq.load_of("fake-mac"), (12.5, 40.0, 75.0))
        asked.assert_called_once_with("fake-mac")
        with patch.object(mq.remote, "reading_there", return_value=({"busyLimit": 75.0, "load": "x"}, None)):
            self.assertEqual(mq.load_of("fake-mac"), (None, None, 75.0))
        with patch.object(mq.remote, "reading_there", side_effect=mq.remote.Unavailable("gone")), \
                self.assertRaises(mq.remote.Unavailable):
            mq.load_of("fake-mac")
        with patch.object(mq, "busy_of", return_value=(50.0, 70.0, "this Mac")), \
                patch.object(mq.resources, "one_minute_load", return_value=9.5):
            self.assertEqual(mq.load_of(None), (9.5, 50.0, 70.0))
        with patch.object(mq, "busy_of", return_value=None), patch.object(mq.resources, "one_minute_load", return_value=None):
            self.assertEqual(mq.load_of(None), (None, None, None))

    def test_load_words_keep_a_failed_reading_apart_from_a_low_one(self):
        own = ". Both count the lane's own work, so neither says what else that Mac was doing"
        cases = [([(70.0, 90.0, 75.0), (40.0, 99.0, 75.0)], "the one-minute load was highest 70, last 40 over 2 readings, "
                  "and the CPU was at most 99% busy" + own),
                 ([(5.0, 10.0, 75.0), None, (None, None, 75.0)], "the one-minute load was highest 5, last 5 over 1 of 3 "
                  "readings, and the CPU was at most 10% busy" + own),
                 ([], "the one-minute load could not be read, and the CPU busy share could not be read"),
                 ([None], "the one-minute load could not be read, and the CPU busy share could not be read")]
        for readings, expected in cases:
            with self.subTest(readings=readings):
                self.assertEqual(mq.load_words("gate", None, readings), f"While gate ran on this Mac, {expected}")
        self.assertIn("on fake-mac", mq.load_words("gate", "fake-mac", []))

    def test_load_words_say_the_wait_to_start_apart_from_the_run(self):
        """A gate's own work is most of the load while it runs: only its wait's readings are of other work alone
        (vocaro/queuekeeper#12)."""
        ran, waited = [(782.0, 99.0, 70.0)], [(178.0, 85.0, 70.0), None, (86.0, 60.0, 70.0)]
        self.assertEqual(mq.load_words("gate", None, ran, waited),
                         "While gate ran on this Mac, the one-minute load was highest 782, last 782 over 1 reading, and "
                         "the CPU was at most 99% busy. Both count the lane's own work, so neither says what else that "
                         "Mac was doing. While it waited to start, before any of its own work, the load was highest 178 "
                         "over 2 of 3 readings, and the CPU was at most 85% busy, against that Mac's busy limit of 70%")
        # The negative control: a wait with nothing read adds no sentence, and no limit is set against the run.
        for nothing in ([], [None]):
            self.assertNotIn("waited", mq.load_words("gate", None, ran, nothing))
        self.assertNotIn("busy limit", mq.load_words("gate", None, ran))

    def test_the_sampler_keeps_a_reading_of_the_lanes_wait_apart_from_its_run(self):
        waits = iter([{"kind": "admission"}, {"kind": None}, None])
        loads = iter([(178.0, 85.0, 70.0), (782.0, 99.0, 70.0), (300.0, 95.0, 70.0), (20.0, 30.0, 70.0)])
        with patch.object(mq, "load_of", side_effect=lambda host: next(loads)), \
                patch.object(mq.remote, "dispatched", return_value=None), \
                patch.object(mq.lane_wait, "current", side_effect=lambda path, since: next(waits)):
            sampler = mq.LoadSampler("/nowhere", "gate", 0).start()
            for _ in range(3): sampler.read()
            said = sampler.finish(None)
        self.assertIn("the one-minute load was highest 782, last 20 over 3 readings", said)
        self.assertIn("While it waited to start, before any of its own work, the load was highest 178 over 1 reading", said)

    def test_the_sampler_keeps_only_the_readings_of_the_mac_the_lane_ran_on(self):
        # Before the dispatch names another Mac, a reading is this Mac's: not the lane's.
        readings = {None: (70.0, 99.0, 75.0), "fake-mac": (12.0, 40.0, 75.0)}
        with patch.object(mq, "load_of", side_effect=readings.get), \
                patch.object(mq.remote, "dispatched", side_effect=[None, "fake-mac"]):
            sampler = mq.LoadSampler("/nowhere", "gate", 0).start()
            sampler.read()
            sampler.read()
            said = sampler.finish("fake-mac")
        self.assertIn("on fake-mac, the one-minute load was highest 12, last 12 over 2 readings", said)
        self.assertNotIn("70", said)

    def test_the_sampler_reads_the_farm_mac_its_wait_record_names_before_the_dispatch_is_filed(self):
        """vocaro/queuekeeper#132: a dispatch's record is filed only when it ends, so the lane's wait record names the
        Mac while the lane runs there, and a failed gate there keeps more than its one reading at the end."""
        readings = {None: (70.0, 99.0, 70.0), "worker": (12.0, 40.0, 90.0)}
        records = iter([{"kind": "admission", "mac": "worker"},
                        {"kind": None, "mac": "worker"},
                        {"kind": None, "mac": "worker"}])
        with patch.object(mq, "load_of", side_effect=readings.get), \
                patch.object(mq.remote, "dispatched", return_value=None), \
                patch.object(mq.lane_wait, "current", side_effect=lambda path, since: next(records)):
            sampler = mq.LoadSampler("/nowhere", "gate", 0).start()
            for _ in range(3): sampler.read()
            said = sampler.finish("worker")
        self.assertIn("on worker, the one-minute load was highest 12, last 12 over 3 readings", said)
        self.assertIn("While it waited to start, before any of its own work, the load was highest 12 over 1 reading", said)
        self.assertNotIn("70", said)
        # The negative control: a record that names this Mac is read here.
        with patch.object(mq, "load_of", side_effect=readings.get) as load_of, \
                patch.object(mq.remote, "dispatched", return_value="worker"), \
                patch.object(mq.lane_wait, "current", return_value={"kind": None, "mac": mq.lane_wait.HERE}):
            mq.LoadSampler("/nowhere", "gate", 0).read()
        load_of.assert_called_once_with(None)

    def test_a_reading_that_raises_reaches_no_gate(self):
        with patch.object(mq, "load_of", side_effect=ValueError("no")), \
                patch.object(mq.remote, "dispatched", side_effect=OSError("no")):
            sampler = mq.LoadSampler("/nowhere", "gate", 0).start()
            sampler.read()
            self.assertEqual(sampler.finish(None), "While gate ran on this Mac, the one-minute load could not be read, and "
                                                   "the CPU busy share could not be read")


class FlakyReruns(Fixture):
    """A failed qk unittest gate's failed tests rerun alone before a bisect, and a batch whose failed tests all pass
    alone and that reaches none of their files lands, with the flake recorded (owner's decision of 2026-11-07, #231)."""
    BUSY = ("cpu", "the CPU is 95% busy, at or above HEAVY_BUSY_LIMIT=75%")
    TEST = "test_flaky.Flaky.test_sometimes"
    PRODUCTION_RERUNS = mq.RERUNS

    def setUp(self):
        super().setUp()
        # Most cases cover what the worker does with the rerun's verdict. Tests that exercise
        # successive attempts set their own limit.
        self.enterContext(patch.object(mq, "RERUNS", 1))
        self.runs, self.plan = self.base / "runs", self.base / "plan"
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_flaky.py").write_text(FLAKY_MODULE.format(runs=str(self.runs), plan=str(self.plan)))
        (self.repo / "tests/test_words.py").write_text(WORDS_MODULE)
        library = self.repo / "src/python/fixturelib"
        library.mkdir(parents=True)
        (library / "__init__.py").write_text("")
        (library / "helper.py").write_text("from . import deeper\nVALUE = 1\n")
        (library / "deeper.py").write_text("DEPTH = 1\n")
        config = self.config()
        # This gate intentionally consumes docs/*.md as test inputs, so its documents keep the code gate.
        config["queue"]["unread"] = False
        config["lanes"]["gate"] = {"command": ["python3", "scripts/qk", "unittest", "-s", "tests", "-v"], "timeout": 600}
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", ".")
        run(self.repo, "git", "commit", "-qm", "Gate on an qk unittest suite")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def assert_gate_failure(self, path):
        """The original failure and assertion survive collection on both supported unittest formats."""
        log = Path(path).read_text()
        # Python 3.9 names the class in parentheses; later versions include the method there too.
        self.assertRegex(log, r"(?m)^FAIL: test_sometimes \(test_flaky\.Flaky(?:\.test_sometimes)?\)$")
        self.assertIn("AssertionError: 'F' == 'F' : run 1 fails, as planned", log)

    def runs_of_the_test(self):
        return len(self.runs.read_text()) if self.runs.exists() else 0

    def tip_message(self):
        run(self.repo, "git", "fetch", "-q", "origin")
        return run(self.repo, "git", "log", "-1", "--format=%B", "origin/main")

    def main_messages(self):
        return run(self.repo, "git", "log", "--format=%B", "origin/main")

    def test_a_test_that_fails_once_and_passes_alone_lands_the_batch_after_a_settle_and_is_recorded(self):
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        self.enterContext(patch.object(mq, "RERUNS", self.PRODUCTION_RERUNS))
        queue, observed = mq.Queue(self.repo), []
        real_run = mq.processes.run

        def read_rerun(command, **kwargs):
            result = real_run(command, **kwargs)
            path = kwargs.get("log_path")
            if path and "-rerun-" in Path(path).name:
                for identifier in ids:
                    pending = agent_results.lookup(queue, identifier)
                    artifact = agent_logs.selected(pending["artifacts"], str(path))
                    self.assertTrue(artifact["current"])
                    self.assertEqual(artifact["kind"], "rerun-log")
                    first = agent_logs.chunk(artifact, limit=4)
                    observed.append((identifier, artifact, first))
            return result

        with self.host([self.BUSY, None]) as (slept, said), patch.object(mq.processes, "run", read_rerun):
            self.assertEqual(self.work(), 0)
        log = said.getvalue()
        entries = [self.state(identifier) for identifier in ids]
        self.assertEqual([entry["state"] for entry in entries], ["landed", "landed"])
        # One gate and its reruns, each alone, after the host settled, and no bisect.
        self.assertEqual(self.runs_of_the_test(), 1 + mq.RERUNS)
        self.assertEqual(len(observed), len(ids) * mq.RERUNS)
        for identifier, artifact, first in observed:
            settled = agent_results.lookup(queue, identifier)
            resumed = agent_logs.selected(settled["artifacts"], cursor=first["nextCursor"])
            self.assertNotIn("current", resumed)
            rest = agent_logs.chunk(resumed, cursor=first["nextCursor"], complete=True)
            self.assertEqual(first["content"] + rest["content"], Path(artifact["path"]).read_text())
        self.assertEqual(sum(slept), mq.SETTLE_POLL)
        self.assertLessEqual(max(slept), mq.REMOVAL_POLL)
        self.assertNotIn("fail together", log)
        self.assertIn(f"gate failed 1 test at ", log)
        self.assertIn(f": {self.TEST}; rerunning each alone up to {mq.RERUNS} times on that commit before a bisect", log)
        self.assertIn("the failed tests run alone again once the host settles", log)
        self.assertIn("no commit of the batch changes its module or a file it imports: landing the batch", log)
        # Recorded in each entry, with both logs, on the tracker and in the landed tip's trailer.
        for entry in entries:
            [flake] = entry["flakes"]
            self.assertEqual(flake["test"], self.TEST)
            self.assertTrue(Path(flake["gateLog"]).is_file())
            self.assert_gate_failure(flake["gateLog"])
            self.assertEqual(len(flake["rerunLogs"]), mq.RERUNS)
            self.assertTrue(all("OK" in Path(path).read_text() for path in flake["rerunLogs"]))
            self.assertEqual(flake["issue"], "https://example.invalid/fixture/issues/1")
        self.assertEqual(entries[0]["landedTip"], entries[1]["landedTip"])
        [tracked] = self.tracked
        self.assertEqual(tracked["test"], self.TEST)
        self.assertIn("the batch landed", tracked["outcome"])
        self.assertIn(f"flaky: {self.TEST} failed the gate at", log)
        tip = self.tip_message()
        self.assertIn(f"{mq.FLAKY}: {self.TEST} failed the gate at ", tip)
        self.assertIn(f"passed alone {mq.RERUNS} times there; gate log {entries[0]['flakes'][0]['gateLog']}", tip)
        self.assertIn("https://example.invalid/fixture/issues/1", tip)
        self.assertEqual(self.main_messages().count(f"{mq.FLAKY}:"), 1)
        self.assertIn("flaky: test_flaky.Flaky.test_sometimes failed the gate at", mq.describe(entries[0]))

    def test_removing_a_failed_entry_while_the_host_settles_requeues_the_survivor(self):
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        removed, survivor = self.add("a", "b")
        queue = mq.Queue(self.repo)
        with self.host([self.BUSY]) as (slept, said):
            pause = mq.pause
            def withdraw(seconds):
                pause(seconds)
                if len(slept) == 1:
                    self.assertIn("the failed tests run alone", queue.round_state()["waiting"])
                    mq.remove(queue, removed, quiet=True)
            with patch.object(mq, "pause", withdraw):
                self.assertEqual(self.work(), 0)
        self.assertEqual(slept, [mq.REMOVAL_POLL])
        self.assertEqual(self.runs_of_the_test(), 2)
        self.assertEqual(self.state(removed)["state"], mq.REMOVED)
        self.assertEqual(self.state(survivor)["state"], mq.LANDED)
        self.assertNotIn("commits fail together", said.getvalue())
        self.assertIn("left the queue while the failed tests waited to run alone", said.getvalue())
        self.assertEqual(self.tracked, [])
        self.assertFalse(queue.round_file.exists())

    def test_a_gate_fail_fast_stopped_at_a_failure_that_then_passes_alone_gates_again_rather_than_land(self):
        """--fail-fast stops the gate once a failed test fails again alone there, before the rest of the suite runs.
        When the worker's reruns then pass, nothing ran the rest, so the batch gates again rather than land as flaky."""
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["gate"]["command"] += ["-j", "1", "--fail-fast"]
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "commit", "-qam", "Stop the gate at a failure that fails again alone")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        # The gate's run and the runner's own run alone fail; every run after them passes.
        self.plan.write_text("FF")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertEqual(self.state(identifier)["state"], "landed", log)
        # The gate and its run alone, the worker's reruns, and the second gate, which passes whole.
        self.assertEqual(self.runs_of_the_test(), 2 + mq.RERUNS + 1, log)
        self.assertIn(f"rerunning each alone up to {mq.RERUNS} times", log)
        self.assertIn("before the rest of the suite ran: gating the batch again", log)
        self.assertNotIn("it imports: landing the batch", log)
        [tracked] = self.tracked
        self.assertIn("so the batch gated again", tracked["outcome"])
        # Landed by a gate that ran whole, so with no flaky trailer.
        self.assertNotIn(f"{mq.FLAKY}:", self.tip_message())

    def test_a_flake_in_an_early_unittest_lane_does_not_land_a_batch_whose_later_lane_fails(self):
        """The gate stops at its first failed lane, so a flake there says nothing of the lanes after it."""
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["later"] = {"timeout": 600, "command": [
            "python3", "-c", "import pathlib, sys; sys.exit(pathlib.Path('breaks').exists())"]}
        config["queue"]["lanes"] = ["gate", "later"]
        self.publish(config, "Gate on two lanes")
        self.plan.write_text("F")
        self.commit("breaks", "breaks")
        [identifier] = self.add("breaks")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log, entry = said.getvalue(), self.state(identifier)
        self.assertEqual(entry["state"], "failed", log)
        self.assertIn("later exited 1", log)
        # The suite ran once whole and once alone: only what had not run was run.
        self.assertEqual(self.runs_of_the_test(), 1 + mq.RERUNS, log)
        [flake] = entry["flakes"]
        self.assertEqual(flake["test"], self.TEST)
        self.assertNotIn("landed", flake["outcome"])
        self.assertNotIn("breaks", self.main_files())

    def test_the_rounds_account_names_the_failure_and_each_rerun_until_the_verdict(self):
        # A wait read the round's empty gates during reruns as a gate that had not started (vocaro/queuekeeper#41).
        self.enterContext(patch.object(mq, "RERUNS", 2))
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        self.add("a", "b")
        queue, seen, settled = mq.Queue(self.repo), [], []
        real = mq.processes.run
        def recorded(command, **options):
            failure = (queue.round_state() or {}).get("failure")
            if failure: seen.append((dict(failure), (options.get("env") or {}).get(mq.lane_wait.VARIABLE)))
            return real(command, **options)
        with patch.object(mq.processes, "run", recorded), \
                self.host([self.BUSY, None], then=lambda: settled.append(queue.round_state())):
            self.assertEqual(self.work(), 0)
        # While the host settles: the failed gate, its log and its failed test, and what the round waits for.
        failure = settled[0]["failure"]
        self.assertEqual((failure["lane"], len(failure["entries"]), failure["tests"], failure["reruns"]),
                         ("gate", 2, [self.TEST], mq.RERUNS))
        self.assertTrue(failure["log"].endswith("-gate.log"), failure)
        self.assertNotIn("test", failure)
        self.assertIn("the failed tests run alone", settled[0]["waiting"])
        # Each rerun, with its log and the wait record its admission writes to.
        self.assertEqual([(each["test"], each["attempt"]) for each, _ in seen],
                         [(self.TEST, attempt) for attempt in range(1, mq.RERUNS + 1)])
        for each, variable in seen:
            self.assertEqual(variable, each["waitRecord"])
            self.assertTrue(each["rerunLog"].endswith(f"-rerun-1-{each['attempt']}.log"), each)
        self.assertFalse(queue.round_file.exists())

    @contextlib.contextmanager
    def farm_mac(self):
        """On collection, move the lane's unittest log into a fake second-Mac dispatch. The live observers
        see no dispatch, so they cannot move the log before the worker collects it (#331)."""
        dispatches = self.base / "dispatches"
        def dispatch(root, name, since):
            own = Path(root) / ".build/queuekeeper" / name / "run.log"
            if not own.exists() or "queuekeeper unittest: " not in own.read_text(errors="replace"): return None, None
            ran = dispatches / f"{len(list(dispatches.glob('*'))) if dispatches.exists() else 0}"
            ran.mkdir(parents=True)
            own.rename(ran / "run.log")
            return ran, "fake-mac"
        with patch.object(mq.remote, "dispatch", side_effect=dispatch), \
                patch.object(mq.remote, "dispatched", return_value=None):
            yield

    def test_a_failed_test_of_a_gate_the_farm_mac_ran_is_rerun_alone_from_its_dispatchs_log(self):
        # The queue's log held only what qk run printed here, with no qk unittest summary, so another Mac's
        # failed test was never rerun and every batch bisected.
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        finish = mq.GateWatch.finish

        def final_poll(watch):
            # Exercise an observation after the lane wrote its log and before the worker collects the dispatch.
            watch.look()
            finish(watch)

        with self.unittest_on_the_farm_mac(), patch.object(mq.GateWatch, "finish", final_poll), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn("gate exited 1 on fake-mac", log)
        self.assertIn(f": {self.TEST}; rerunning each alone up to {mq.RERUNS} times on that commit before a bisect", log)
        self.assertNotIn("no qk unittest summary", log)
        self.assertNotIn("fail together", log)
        entries = [self.state(identifier) for identifier in ids]
        self.assertEqual([entry["state"] for entry in entries], ["landed", "landed"])
        self.assert_gate_failure(entries[0]["flakes"][0]["gateLog"])

    def make_gate_a_group(self, other_status):
        """Make the gate a group of the qk unittest suite and a lane that exits other_status, as the toolkit's is (#289)."""
        declared = json.loads((self.repo / "queuekeeper.json").read_text())
        declared["lanes"]["suite"] = declared["lanes"]["gate"]
        declared["lanes"]["other"] = {"command": ["python3", "-c", f"raise SystemExit({other_status})"], "timeout": 600}
        declared["lanes"]["gate"] = {"parallel": ["suite", "other"], "resource": "heavy"}
        (self.repo / "queuekeeper.json").write_text(json.dumps(declared))
        run(self.repo, "git", "add", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "Gate on a group of lanes")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def test_a_flake_in_a_groups_eng_unittest_lane_reruns_alone_and_the_batch_lands(self):
        self.make_gate_a_group(0)
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f": {self.TEST}; rerunning each alone up to {mq.RERUNS} times on that commit before a bisect", log)
        self.assertNotIn("no qk unittest summary", log)
        self.assertEqual(self.runs_of_the_test(), 1 + mq.RERUNS)
        entries = [self.state(identifier) for identifier in ids]
        self.assertEqual([entry["state"] for entry in entries], ["landed", "landed"])
        self.assert_gate_failure(entries[0]["flakes"][0]["gateLog"])

    def test_a_fail_fast_group_cut_short_by_a_failure_that_then_passes_alone_gates_again_rather_than_land(self):
        """A group with failFast ends at its first failed lane, so its other lanes never finish. When the worker's
        reruns of that lane's failed test then pass, nothing ran the rest, so the batch gates again rather than land as
        flaky (vocaro/queuekeeper#256)."""
        self.make_gate_a_group(0)
        declared = json.loads((self.repo / "queuekeeper.json").read_text())
        # The other lane hangs in the first gate, until the group stops it, and passes at once in any later one.
        seen = self.base / "other-ran"
        declared["lanes"]["other"]["command"] = [
            "python3", "-c", f"import pathlib, time\nseen = pathlib.Path({str(seen)!r})\nfirst = not seen.exists()\n"
            "seen.touch()\nif first: time.sleep(600)"]
        declared["lanes"]["gate"]["failFast"] = True
        (self.repo / "queuekeeper.json").write_text(json.dumps(declared))
        run(self.repo, "git", "commit", "-qam", "End the gate at its first failed lane")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.plan.write_text("F")
        self.commit("a", "a")
        [identifier] = self.add("a")
        started = time.monotonic()
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertLess(time.monotonic() - started, 300, log)
        self.assertEqual(self.state(identifier)["state"], "landed", log)
        # The gate, the worker's reruns, and the second gate, which runs whole and passes.
        self.assertEqual(self.runs_of_the_test(), 1 + mq.RERUNS + 1, log)
        self.assertIn(f"rerunning each alone up to {mq.RERUNS} times", log)
        self.assertIn("gate stopped at its first failed lane, suite, before other finished: gating the batch again", log)
        self.assertNotIn("it imports: landing the batch", log)
        [tracked] = self.tracked
        self.assertIn("before the rest of its group, other, ran, so the batch gated again", tracked["outcome"])
        self.assertNotIn(f"{mq.FLAKY}:", self.tip_message())

    @contextlib.contextmanager
    def dispatched_once_each_run_ends(self, file):
        """A gate another Mac ran: once each qk run has ended, as remote.execute returns it, file(own, dispatches) moves
        what the lane left in its directory own of the worker's checkout into a new fake dispatch it makes under
        dispatches and returns, or returns None for a run that sent none. remote.dispatch only looks dispatches up, as
        the real one does. The gate's watch and samplers look them up while the lane runs, which a busy host makes them
        do once a lane outlasts WATCH_POLL: here they look all through every lane, so the verdict cannot depend on when
        they do. A lookup that moved a lane's output mid-run made qk run fail on this Mac (vocaro/queuekeeper#17,
        vocaro/queuekeeper#110, vocaro/queuekeeper#111, vocaro/queuekeeper#144)."""
        dispatches, made = self.base / "dispatches", {}
        real = mq.processes.run
        def returned(command, *arguments, cwd=None, **options):
            try: return real(command, *arguments, cwd=cwd, **options)
            finally:
                if list(command[:3]) == ["python3", "scripts/qk", "run"] and cwd is not None:
                    ran = file(Path(cwd) / ".build/queuekeeper" / str(command[-1]), dispatches)
                    if ran is not None: made.setdefault((Path(cwd).resolve(), command[-1]), []).append((time.time(), ran))
        def dispatch(root, name, since):
            found = [ran for started, ran in made.get((Path(root).resolve(), name), []) if started >= since]
            return (found[-1], "fake-mac") if found else (None, None)
        with patch.object(mq.processes, "run", returned), patch.object(mq.remote, "dispatch", side_effect=dispatch), \
                patch.object(mq, "WATCH_POLL", 0.01), patch.object(mq, "BUSY_SAMPLE", 0.01):
            yield

    @staticmethod
    def new_dispatch(dispatches):
        ran = dispatches / f"{len(list(dispatches.glob('*'))) if dispatches.exists() else 0}"
        ran.mkdir(parents=True)
        return ran

    def group_on_the_farm_mac(self, keep_lanes=True):
        """A group gate another Mac ran: its lanes' logs and receipts are only in a dispatch's lanes/, as queuekeeper
        files them, and none is left in the worker's checkout; its run.log is empty. Without keep_lanes the dispatch
        brought none back."""
        def file(own, dispatches):
            if not (own / "lanes").is_dir(): return None
            ran = self.new_dispatch(dispatches)
            (ran / "run.log").write_text("")
            if keep_lanes: (own / "lanes").rename(ran / "lanes")
            else: shutil.rmtree(own / "lanes")
            return ran
        return self.dispatched_once_each_run_ends(file)

    def unittest_on_the_farm_mac(self, keep_log=True):
        """A qk unittest gate another Mac ran: what it printed, with qk unittest's summary, is only in its dispatch's
        run.log, and none is left in the worker's checkout. Without keep_log the dispatch kept no run.log."""
        def file(own, dispatches):
            log = own / "run.log"
            try:
                if "queuekeeper unittest: " not in log.read_text(errors="replace"): return None
            except OSError: return None
            ran = self.new_dispatch(dispatches)
            if keep_log: log.rename(ran / "run.log")
            else: log.unlink()
            return ran
        return self.dispatched_once_each_run_ends(file)

    def test_a_flake_in_a_group_gate_the_farm_mac_ran_reruns_from_its_dispatchs_lane_log(self):
        # A dispatched group's run.log is empty and its output holds qk unittest's summary only indented, in a
        # failed lane's tail; the lane's own log came back to the dispatch, not to the worker's checkout.
        self.make_gate_a_group(0)
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        with self.group_on_the_farm_mac(), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn("gate exited 1 on fake-mac", log)
        self.assertIn(f": {self.TEST}; rerunning each alone up to {mq.RERUNS} times on that commit before a bisect", log)
        self.assertNotIn("no qk unittest summary", log)
        entries = [self.state(identifier) for identifier in ids]
        self.assertEqual([entry["state"] for entry in entries], ["landed", "landed"])
        self.assert_gate_failure(entries[0]["flakes"][0]["gateLog"])

    def test_a_group_gate_whose_dispatch_brought_no_lane_logs_bisects_and_says_why(self):
        # The negative control: with no receipt, no lane is known to have passed, so nothing is rerun.
        self.make_gate_a_group(0)
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        self.add("a", "b")
        with self.group_on_the_farm_mac(keep_lanes=False), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertIn("gate's lane other did not pass, which no rerun of a Python test can clear: bisecting", said.getvalue())
        self.assertNotIn("rerunning each alone", said.getvalue())

    def test_a_failed_remote_group_gate_reports_the_unittest_members_summary_and_assertion_in_the_wait(self):
        self.make_gate_a_group(1)
        self.plan.write_text("F")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.group_on_the_farm_mac(), contextlib.redirect_stdout(io.StringIO()) as worker:
            self.assertEqual(self.work(), 0, worker.getvalue())
        entry = self.state(identifier)
        self.assertEqual(entry["state"], mq.FAILED)
        gate_log = Path(entry["log"]).read_text()
        [summary] = [line for line in gate_log.splitlines() if line.startswith("queuekeeper unittest: ") and
                     "FAILED: test_flaky" in line]
        with contextlib.redirect_stdout(io.StringIO()) as waited:
            self.assertEqual(mq.wait(self.repo, identifier, 1), 1)
        self.assertIn(summary, waited.getvalue())
        self.assertIn("AssertionError: 'F' == 'F' : run 1 fails, as planned", waited.getvalue())
        self.assertIn("remote dispatch run.log:", waited.getvalue())

    def test_a_group_whose_other_lane_failed_too_bisects_without_a_rerun(self):
        # The negative control: passing reruns of the Python tests must not land a batch another lane failed.
        self.make_gate_a_group(1)
        self.plan.write_text("F")
        self.commit("a", "a")
        self.add("a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn("gate's lane other did not pass, which no rerun of a Python test can clear: bisecting", log)
        self.assertNotIn("rerunning each alone", log)
        self.assertEqual(self.runs_of_the_test(), 1)

    def test_a_farm_mac_gate_whose_dispatch_kept_no_log_bisects_and_says_why(self):
        # The negative control: a dispatch with no run.log gives the rerun nothing to read.
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        # Its stand-in once removed the lane's run.log whenever it was looked up, and the gate's watch looks while the
        # lane runs: a passing gate of the bisect that outlasted WATCH_POLL lost its log and failed (#144).
        with self.unittest_on_the_farm_mac(keep_log=False), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn("gate exited 1 on fake-mac", log)
        self.assertIn("gate failed with no failed test to rerun alone (its log has no qk unittest summary): bisecting",
                      log)
        self.assertNotIn("rerunning each alone", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"], log)

    def test_a_test_that_passes_and_fails_alone_is_flaky_and_the_batch_gates_again_without_a_bisect(self):
        # The gate fails, the first rerun passes and the second fails (vocaro/queuekeeper#692). Every run after passes.
        self.enterContext(patch.object(mq, "RERUNS", 2))
        self.plan.write_text("F.F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"{self.TEST} failed alone on rerun 2 (exit 1) after passing alone on the same commit, so it is "
                      "flaky", log)
        self.assertIn("so no commit is blamed: gating the batch again", log)
        self.assertNotIn("fail together", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"])
        self.assertEqual(self.runs_of_the_test(), 3 + 1)
        [tracked] = self.tracked
        self.assertIn("so the batch gated again", tracked["outcome"])
        for identifier in ids:
            [flake] = self.state(identifier)["flakes"]
            self.assertEqual(len(flake["rerunLogs"]), 1)
            self.assertIn("FAILED", Path(flake["failedRerun"]).read_text())
            self.assertIn("passed alone 1 times before failing alone", mq.describe(self.state(identifier)))
            found = agent_results.lookup(mq.Queue(self.repo), identifier)
            self.assertEqual(found["flakes"][0]["reruns"], {"status": "mixed", "count": 1})
            reruns = [item for item in found["artifacts"] if item["kind"] == "rerun-log"]
            self.assertIn(flake["failedRerun"], [item["path"] for item in reruns])
        # Landed by a gate that passed whole, so with no flaky trailer.
        self.assertNotIn(f"{mq.FLAKY}:", self.main_messages())

    def test_a_flaky_test_that_fails_the_next_gate_too_bisects_rather_than_gate_again_for_ever(self):
        self.enterContext(patch.object(mq, "RERUNS", 2))
        self.plan.write_text("F.FF.F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertEqual(log.count("so no commit is blamed: gating the batch again"), 1)
        self.assertIn("already gated again for that, so bisecting", log)
        self.assertIn("2 commits fail together: next the oldest 1", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"])
        self.assertEqual(self.runs_of_the_test(), 6 + 2)

    WORDS = "test_words.Words.test_spelling"

    def test_a_real_failure_whose_output_names_a_path_one_commit_changes_sends_that_commit_back_without_a_bisect(self):
        self.commit("c", "c")
        self.commit("docs/a.md", "a", "The wrongword\n")
        self.commit("docs/b.md", "b", "The word\n")
        ids = self.add("c", "a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"{self.WORDS} failed again alone, on rerun 1 (exit 1), so the failure is real", log)
        self.assertIn(f"blaming {ids[1]} (Add docs/a.md): {self.WORDS}, which failed alone, as its failure names "
                      f"docs/a.md, which only {ids[1]} changes; it passed alone without this entry, on the batch's "
                      f"other entries, {ids[0]}, {ids[2]}, which gate again at once; sending it back and gating the "
                      "other 2 at once instead of bisecting", log)
        self.assertNotIn("fail together", log)
        entries = [self.state(identifier) for identifier in ids]
        self.assertEqual([entry["state"] for entry in entries], ["landed", "failed", "landed"])
        self.assertIn("its failure names docs/a.md", entries[1]["why"])
        [failure] = events.read(mq.Queue(self.repo).directory, kinds=["entry.failed"])
        self.assertEqual(failure["failureKind"], "test")
        self.assertIn(f"on the batch's other entries, {ids[0]}, {ids[2]}, which gate again at once", entries[1]["why"])
        # One gate for the batch and one for the other two, with no half gated.
        self.assertEqual(self.runs_of_the_test(), 2)
        self.assertEqual(self.tracked, [])

    def test_a_real_failure_of_a_test_whose_import_one_commit_changes_sends_that_commit_back(self):
        self.plan.write_text("FF")
        self.commit("b", "b")
        self.commit("src/python/fixturelib/helper.py", "a", "from . import deeper\nVALUE = 1  # changed\n")
        ids = self.add("b", "a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"blaming {ids[1]} (Add src/python/fixturelib/helper.py): {self.TEST}, which failed alone, as it "
                      f"imports src/python/fixturelib/helper.py, which only {ids[1]} changes; it passed alone without "
                      f"this entry, on the batch's other entry, {ids[0]}, which gate again at once", log)
        self.assertNotIn("fail together", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "failed"])
        # The gate, the rerun that confirmed the failure, the run without the blamed entry, and the other's gate.
        self.assertEqual(self.runs_of_the_test(), 4)

    def test_a_failure_another_entry_brings_through_a_file_the_test_reads_is_traced_to_that_entry(self):
        # On 2026-11-16 a test read queuekeeper.json, which one entry changed, while the other entry changed a module
        # it imports; blame named the second alone and sent it back for the first's failure (vocaro/queuekeeper#183).
        module = (self.repo / "tests/test_flaky.py").read_text().replace(
            "    def test_steady(self):",
            "    def test_reads(self):\n"
            "        found = (pathlib.Path(__file__).resolve().parents[1] / 'data/setting.txt').exists()\n"
            "        self.assertFalse(found, 'a setting was found')\n\n"
            "    def test_steady(self):")
        self.commit("tests/test_flaky.py", "reads", module)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("data/setting.txt", "a", "on\n")
        self.commit("src/python/fixturelib/helper.py", "b", "from . import deeper\nVALUE = 1  # changed\n")
        ids = self.add("a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        reads = "test_flaky.Flaky.test_reads"
        self.assertIn(f"{reads} failed again alone, on rerun 1 (exit 1), so the failure is real", log)
        self.assertIn(f"{ids[1]} is blamed, but {reads} failed without it too, on the batch's other entries "
                      f"({ids[0]}), so the blame is not confirmed", log)
        self.assertNotIn(f"blaming {ids[1]}", log)
        self.assertIn(f"blaming {ids[0]} (Add data/setting.txt): {reads}, which failed alone, failed on origin/main "
                      "with this entry alone, and passed on origin/main", log)
        self.assertNotIn("fail together", log)
        # The entry that brings the file goes back, and the one its imports named lands.
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["failed", "landed"])

    def tree_test(self, condition):
        """Give main a test that reads the whole tree rather than what it imports, as a repository-wide rule does, and
        fails when condition, an expression on names, the files of the tree's rules folder, is true."""
        (self.repo / "tests/test_tree.py").write_text(
            "import pathlib, unittest\n\n\nclass Tree(unittest.TestCase):\n    def test_rule(self):\n"
            "        names = {path.name for path in pathlib.Path(__file__).resolve().parents[1].glob('rules/*')}\n"
            f"        self.assertFalse({condition}, 'a rule is broken')\n")
        run(self.repo, "git", "add", "tests/test_tree.py")
        run(self.repo, "git", "commit", "-qm", "Add a rule of the whole tree")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        return "test_tree.Tree.test_rule"

    def test_a_whole_tree_test_that_one_entry_breaks_is_traced_to_it_with_one_admission_and_no_half_gated(self):
        # On 2026-12-26 such a test, which took 2 seconds, had a batch of 6 bisected by whole gates for hours.
        test = self.tree_test("'d' in names")
        for name in "abcde": self.commit(f"rules/{name}", name)
        ids = self.add(*"abcde")
        admitted, real = [], mq.processes.run

        def ran(command, **options):
            if "admit" in command: admitted.append(command)
            return real(command, **options)

        with patch.object(mq.processes, "run", ran), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"{test} reaches no entry of the batch's 5", log)
        self.assertIn(f"blaming {ids[3]} (Add rules/d): {test}, which failed alone, failed on origin/main with this entry "
                      "alone, and passed on origin/main; sending it back and gating the other 4 at once", log)
        self.assertNotIn("fail together", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids],
                         ["landed", "landed", "landed", "failed", "landed"])
        self.assertEqual(len(admitted), 1)
        # The steady test of the suite runs once a gate: the batch's, and the other four's.
        self.assertEqual(self.runs_of_the_test(), 2)
        [failure] = events.read(mq.Queue(self.repo).directory, kinds=["entry.failed"])
        self.assertEqual(failure["failureKind"], "test")

    def test_entries_that_break_a_test_only_together_still_bisect(self):
        test = self.tree_test("{'a', 'b'} <= names")
        self.commit("rules/a", "a"); self.commit("rules/b", "b")
        ids = self.add("a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"found no one entry to blame ({test} fails from {ids[1]} on, which passes it alone): bisecting", log)
        self.assertIn("2 commits fail together", log)
        self.assertNotIn("blaming", log)

    def test_a_trace_that_gets_no_admission_bisects(self):
        self.tree_test("'a' in names")
        self.commit("rules/a", "a"); self.commit("rules/b", "b")
        ids = self.add("a", "b")
        real = mq.processes.run
        with patch.object(mq.processes, "run", lambda command, **options: mq.resources.BUSY if "admit" in command
                          else real(command, **options)), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"could not be traced to an entry (exit {mq.resources.BUSY}): bisecting; see ", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["failed", "landed"])

    def test_a_failure_that_two_commits_each_bring_sends_them_back_one_after_the_other(self):
        self.commit("docs/a.md", "a", "The wrongword\n")
        self.commit("docs/b.md", "b", "The wrongword\n")
        ids = self.add("a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"{self.WORDS} reaches 2 entries of the batch's 2 ({ids[0]}: its failure names docs/a.md; "
                      f"{ids[1]}: its failure names docs/b.md), so its imports and output blame no commit", log)
        self.assertIn(f"blaming {ids[0]} (Add docs/a.md)", log)
        self.assertNotIn("fail together", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["failed", "failed"])

    def test_failed_tests_that_reach_different_commits_send_one_back_and_gate_the_other_again(self):
        self.plan.write_text("FF")
        self.commit("docs/a.md", "a", "The wrongword\n")
        self.commit("src/python/fixturelib/helper.py", "b", "from . import deeper\nVALUE = 1  # changed\n")
        ids = self.add("a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn("the failed tests reach different entries (", log)
        self.assertIn(f"blaming {ids[0]} (Add docs/a.md): {self.WORDS}, which failed alone", log)
        self.assertNotIn("fail together", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["failed", "landed"])

    def test_a_test_whose_module_cannot_be_found_is_traced_to_its_entry(self):
        self.commit("docs/a.md", "a", "The wrongword\n")
        self.commit("b", "b")
        ids = self.add("a", "b")
        with patch.object(mq, "imported_files", return_value=None), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"the worker cannot find the module of {self.WORDS}, so its imports blame no commit", log)
        self.assertIn(f"blaming {ids[0]} (Add docs/a.md)", log)
        self.assertNotIn("fail together", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["failed", "landed"])

    @contextlib.contextmanager
    def unmeasured_rerun(self):
        run_test = mq.processes.run

        def rerun(command, **options):
            if command[-1] == self.TEST and mq.lane_wait.VARIABLE in (options.get("env") or {}):
                options["log_path"].write_text("queuekeeper unittest: UNMEASURED: test timed out\n")
                return mq.lane_results.UNMEASURED
            return run_test(command, **options)

        with patch.object(mq.processes, "run", rerun):
            yield

    def test_a_rerun_with_no_verdict_beside_one_confirmed_failure_sends_its_entry_back(self):
        self.plan.write_text("F")
        self.commit("docs/a.md", "a", "The wrongword\n")
        self.commit("b", "b")
        ids = self.add("a", "b")
        with self.unmeasured_rerun(), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"blaming {ids[0]} (Add docs/a.md): {self.WORDS}, which failed alone", log)
        self.assertIn(f"{self.TEST} gave no verdict alone, on rerun 1", log)
        self.assertNotIn("fail together", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["failed", "landed"])
        [failure] = events.read(mq.Queue(self.repo).directory, kinds=["entry.failed"])
        self.assertNotIn("failureKind", failure)
        # The batch gate and b's gate both run the unresolved test. It is left out of the blame probe.
        self.assertEqual(self.runs_of_the_test(), 2)
        self.assertEqual(self.tracked, [])

    def test_a_rerun_with_no_verdict_and_no_confirmed_failure_still_bisects(self):
        self.plan.write_text("F")
        self.commit("src/python/fixturelib/helper.py", "a", "from . import deeper\nVALUE = 1  # changed\n")
        self.commit("b", "b")
        ids = self.add("a", "b")
        with self.unmeasured_rerun(), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"{self.TEST} gave no verdict alone, on rerun 1", log)
        self.assertIn("no rerun confirmed a failure, so no commit is blamed: bisecting", log)
        self.assertIn("2 commits fail together", log)
        self.assertNotIn("blaming", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"])
        for identifier in ids:
            found = agent_results.lookup(mq.Queue(self.repo), identifier)
            [rerun] = [item for item in found["artifacts"] if item["kind"] == "rerun-log"]
            self.assertEqual(agent_logs.chunk(rerun, complete=True)["content"],
                             "queuekeeper unittest: UNMEASURED: test timed out\n")
        self.assertEqual(self.tracked, [])

    def test_a_flake_beside_a_real_failure_that_points_at_one_entry_sends_it_back_and_files_the_flake(self):
        # The flaky test fails in the gate only; the spelling failure is real and names a. Until 2026-11-19 the flake
        # stopped the blame and the batch bisected, which cost about an hour in vocaro/queuekeeper#88; now a is sent
        # back at once, the flake is filed, and b gates again.
        self.plan.write_text("F")
        self.commit("docs/a.md", "a", "The wrongword\n")
        self.commit("b", "b")
        ids = self.add("a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"{self.TEST} passed alone beside the real failure, so blame weighs the confirmed failures "
                      "alone, and the flakes are filed only if one entry is blamed", log)
        self.assertIn(f"blaming {ids[0]} (Add docs/a.md): {self.WORDS}, which failed alone, as its failure names "
                      f"docs/a.md, which only {ids[0]} changes; it passed alone without this entry", log)
        self.assertNotIn("fail together", log)
        entries = [self.state(identifier) for identifier in ids]
        self.assertEqual([entry["state"] for entry in entries], ["failed", "landed"])
        self.assertIn(f"{self.TEST} failed the gate too but passed alone, a flake filed apart from this entry",
                      entries[0]["why"])
        # The flake is filed as any, once, and recorded in both entries of the batch it failed.
        self.assertIn(f"flaky: {self.TEST} failed the gate at", log)
        [tracked] = self.tracked
        self.assertEqual(tracked["test"], self.TEST)
        self.assertIn(f"blamed on {ids[0]}", tracked["outcome"])
        for entry in entries: self.assertEqual([flake["test"] for flake in entry["flakes"]], [self.TEST])
        # The gate, its reruns, and b's gate: no half was gated.
        self.assertEqual(self.runs_of_the_test(), 1 + mq.RERUNS + 1)

    def break_main(self):
        """Put a misspelling on origin/main, which test_words fails for and no entry changes."""
        self.commit("docs/old.md", "old", "The wrongword\n")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def held_for_main(self, ids, log):
        """The hold's reason, once every entry of ids still waits and nothing was bisected or sent back."""
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["queued"] * len(ids), log)
        self.assertNotIn("fail together", log)
        self.assertNotIn("blaming", log)
        held = mq.Queue(self.repo).held()
        self.assertIsNotNone(held, log)
        self.assertTrue(held.startswith("for a session, not the owner: "), held)
        self.assertIn("No entry is sent back. Queue a fix with `qk land --front`", held)
        [event] = [event for event in events.read(mq.Queue(self.repo).directory) if event["kind"] == "queue.held"]
        self.assertEqual(event["cause"], "main-broken")
        return held

    def worked(self):
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        return said.getvalue()

    def test_a_test_that_main_fails_too_holds_the_queue_and_a_fix_put_first_lands_everything(self):
        # A flake beside it is not filed, as nothing came of the batch.
        self.plan.write_text("F")
        self.break_main()
        base = run(self.repo, "git", "rev-parse", "origin/main").strip()
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        log = self.worked()
        self.assertIn(f"{self.TEST} passed alone beside the real failure", log)
        held = self.held_for_main(ids, log)
        self.assertIn(f"{self.WORDS} fails on origin/main at {base[:12]} without any entry, 3 of 3 times alone on ", held)
        traces = re.findall(r"\S+-trace-\d+\.log", held)
        self.assertEqual(len(traces), 3)
        self.assertTrue(all("wrongword" in Path(path).read_text() for path in traces))
        self.assertEqual(self.tracked, [])
        # The gate and its reruns: neither half was gated.
        self.assertEqual(self.runs_of_the_test(), 1 + mq.RERUNS)
        self.commit("docs/old.md", "fix", "The right word\n")
        [fix] = self.add("fix")
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(io.StringIO()):
            mq.move_to_front(mq.Queue(self.repo), fix)
            mq.resume(self.repo)
        log = self.worked()
        self.assertEqual([self.state(identifier)["state"] for identifier in [fix, *ids]], ["landed"] * 3, log)
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_batch_that_holds_the_fix_for_main_lands(self):
        self.break_main()
        self.commit("a", "a")
        self.commit("docs/old.md", "fix", "The right word\n")
        ids = self.add("a", "fix")
        log = self.worked()
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"], log)

    def test_a_lone_entry_is_not_sent_back_for_a_test_that_main_fails_too_and_a_resume_with_no_fix_holds_again(self):
        self.break_main()
        self.commit("a", "a")
        ids = self.add("a")
        log = self.worked()
        self.assertIn(f"checking whether origin/main fails {self.WORDS} too, by running only it there", log)
        self.held_for_main(ids, log)
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(io.StringIO()): mq.resume(self.repo)
        before = self.runs_of_the_test()
        self.worked()
        self.assertEqual(self.runs_of_the_test(), before + 1)
        self.assertIsNotNone(mq.Queue(self.repo).held())
        self.assertEqual(self.state(ids[0])["state"], "queued")

    def test_a_test_that_main_fails_only_sometimes_is_a_flake_and_the_batch_gates_again(self):
        # The gate, the rerun and the first run on main fail; the second there passes.
        self.plan.write_text("FFF.")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        log = self.worked()
        self.assertIn(f"{self.TEST} both passed and failed alone on origin/main, so no commit is blamed: gating the "
                      "batch again", log)
        self.assertNotIn("fail together", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"], log)
        self.assertEqual(self.runs_of_the_test(), 4 + 1)
        [tracked] = self.tracked
        self.assertIn("both passed and failed alone on origin/main, so the batch gated again", tracked["outcome"])
        self.assertIn("both failed and passed alone on origin/main", mq.describe(self.state(ids[0])))

    def test_a_test_that_is_flaky_on_main_again_holds_rather_than_gate_again_for_ever(self):
        self.plan.write_text("FFF.FFF.")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        log = self.worked()
        held = self.held_for_main(ids, log)
        self.assertIn(f"{self.TEST} both failed and passed alone on origin/main at ", held)
        self.assertEqual(log.count("gating the batch again"), 1)
        self.assertEqual(self.runs_of_the_test(), 8)

    def test_a_flake_beside_a_real_failure_that_two_entries_bring_is_filed_once(self):
        self.plan.write_text("F")
        self.commit("docs/a.md", "a", "The wrongword\n")
        self.commit("docs/b.md", "b", "The wrongword\n")
        ids = self.add("a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"{self.TEST} passed alone beside the real failure", log)
        self.assertIn(f"{self.WORDS} reaches 2 entries of the batch's 2", log)
        self.assertIn(f"blaming {ids[0]} (Add docs/a.md)", log)
        self.assertNotIn("fail together", log)
        self.assertEqual([flake["test"] for flake in self.tracked], [self.TEST])
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["failed", "failed"])

    def changing(self, note, module=None):
        """tests/test_flaky.py, or module, with test_sometimes's own body given one more statement, naming note."""
        module = module if module is not None else self.main_module()
        line = "    def test_sometimes(self):\n"
        return module.replace(line, f"{line}        note = {note!r}\n", 1)

    def test_a_test_whose_body_one_entry_changes_that_fails_once_sends_that_entry_back_and_files_nothing(self):
        # Owner's decision of 2026-11-19 on vocaro/queuekeeper#129: a test origin/main has, whose method exactly one
        # entry changes, fails the gate and passes alone: that entry answers for it, as for a test it adds.
        self.plan.write_text("F")
        self.commit("b", "b")
        self.commit("tests/test_flaky.py", "a", self.changing("a"))
        ids = self.add("b", "a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"{self.TEST} passed alone, but of the batch's 2 only {ids[1]} changes its body, so it is no "
                      "flake and no issue is filed", log)
        self.assertIn(f"blaming {ids[1]} (Add tests/test_flaky.py), which changes {self.TEST}; sending it back and "
                      "gating the other 1 at once instead of bisecting", log)
        self.assertNotIn("fail together", log)
        self.assertNotIn("flaky:", log)
        entries = [self.state(identifier) for identifier in ids]
        self.assertEqual([entry["state"] for entry in entries], ["landed", "failed"])
        self.assertIn(f"{self.TEST}, a test whose body this entry alone of the batch changes, failed the gate and then "
                      f"passed alone {mq.RERUNS} times on that commit", entries[1]["why"])
        self.assertEqual(self.tracked, [])
        self.assertTrue(all("flakes" not in entry for entry in entries))
        # The gate, its reruns and b's gate alone.
        self.assertEqual(self.runs_of_the_test(), 1 + mq.RERUNS + 1)

    def test_a_test_whose_module_but_not_body_one_entry_changes_is_still_a_flake_and_bisects(self):
        # a changes test_steady beside it, not test_sometimes: changing only the module is not enough to be blamed.
        self.plan.write_text("F")
        module = self.main_module().replace("        self.assertEqual(helper.VALUE, 1)\n",
                                            "        self.assertEqual(helper.VALUE, 1)\n        self.assertTrue(True)\n")
        self.commit("b", "b")
        self.commit("tests/test_flaky.py", "a", module)
        ids = self.add("b", "a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertNotIn("changes its body", log)
        self.assertNotIn("blaming", log)
        self.assertIn(f"flaky: {self.TEST} failed the gate at", log)
        self.assertIn("2 commits fail together", log)
        [tracked] = self.tracked
        self.assertEqual(tracked["test"], self.TEST)

    def test_a_test_whose_body_two_entries_change_is_still_a_flake_and_bisects(self):
        self.plan.write_text("F")
        self.commit("tests/test_flaky.py", "a", self.changing("a"))
        self.commit("tests/test_flaky.py", "b", self.changing("b", (self.repo / "tests/test_flaky.py").read_text()),
                    start="a")
        ids = self.add("a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertNotIn("changes its body", log)
        self.assertNotIn("blaming", log)
        self.assertIn(f"flaky: {self.TEST} failed the gate at", log)
        self.assertIn("2 commits fail together", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"])

    def test_a_test_module_the_batch_adds_that_fails_once_and_passes_alone_sends_its_entry_back_and_files_nothing(self):
        # On 2026-11-13 a test a batch added failed its first gate and passed alone, and the queue filed it as a
        # flake to harden (vocaro/queuekeeper#129); a test origin/main lacks has no history to be a flake by.
        added_runs, added_plan = self.base / "added-runs", self.base / "added-plan"
        added_plan.write_text("F")
        self.commit("b", "b")
        self.commit("tests/test_added.py", "a", FLAKY_MODULE.format(runs=str(added_runs), plan=str(added_plan)))
        ids = self.add("b", "a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        test = "test_added.Flaky.test_sometimes"
        self.assertIn(f"{test} passed alone, but origin/main has no such test, as the batch adds it, so it is no flake "
                      "and no issue is filed", log)
        self.assertIn(f"blaming {ids[1]} (Add tests/test_added.py), which adds {test}; sending it back and gating the "
                      "other 1 at once instead of bisecting", log)
        self.assertNotIn("fail together", log)
        self.assertNotIn("flaky:", log)
        entries = [self.state(identifier) for identifier in ids]
        self.assertEqual([entry["state"] for entry in entries], ["landed", "failed"])
        self.assertIn(f"{test}, a test this entry adds, failed the gate and then passed alone {mq.RERUNS} times on that "
                      "commit. origin/main has no such test, so it has no history to call it flaky by, and no "
                      "flaky-test issue is filed: fix it before this entry lands. Fix it and add it again.",
                      entries[1]["why"])
        self.assertEqual(len(added_runs.read_text()), 1 + mq.RERUNS)
        self.assertEqual(self.tracked, [])
        self.assertTrue(all("flakes" not in entry for entry in entries))
        self.assertNotIn(f"{mq.FLAKY}:", self.main_messages())

    def test_a_test_method_a_lone_entry_adds_to_an_existing_class_that_fails_once_sends_it_back(self):
        added_runs = self.base / "added-runs"
        method = (f"    def test_added(self):\n        runs = pathlib.Path({str(added_runs)!r})\n"
                  "        done = len(runs.read_text()) if runs.exists() else 0\n"
                  "        runs.write_text(\"x\" * (done + 1))\n"
                  "        self.assertTrue(done, \"the first run fails\")\n\n")
        module = (self.repo / "tests/test_flaky.py").read_text().replace("    def test_steady(self):",
                                                                         method + "    def test_steady(self):")
        self.commit("tests/test_flaky.py", "a", module)
        [identifier] = self.add("a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        test = "test_flaky.Flaky.test_added"
        self.assertIn(f"{test} passed alone, but origin/main has no such test", log)
        self.assertIn(f"blaming {identifier} (Add tests/test_flaky.py), which adds {test}; sending it back\n", log)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed")
        self.assertIn(f"{test}, a test this entry adds, failed the gate", entry["why"])
        # The test the entry changes but origin/main already has passed the gate, and nothing was filed.
        self.assertEqual(self.runs_of_the_test(), 1)
        self.assertEqual(self.tracked, [])
        self.assertNotIn("flakes", entry)

    ADDED_METHOD = ("    def test_added(self):\n        runs = pathlib.Path({runs!r})\n"
                    "        done = len(runs.read_text()) if runs.exists() else 0\n"
                    "        runs.write_text(\"x\" * (done + 1))\n"
                    "        self.assertTrue(done, \"the first run fails\")\n\n")

    def main_module(self):
        """tests/test_flaky.py as origin/main has it, whatever branch the clone has checked out."""
        return run(self.repo, "git", "show", "origin/main:tests/test_flaky.py") + "\n"

    def adding(self, runs):
        """tests/test_flaky.py with a test_added method, which fails its first run only, before test_steady."""
        return self.main_module().replace(
            "    def test_steady(self):", self.ADDED_METHOD.format(runs=str(runs)) + "    def test_steady(self):")

    def test_an_added_test_is_blamed_on_the_entry_that_defines_it_not_another_that_changes_its_module(self):
        # Both entries change the test's module, but only a's tip defines the new test: b, which only adds a comment
        # there, is not the test's author and lands (vocaro/queuekeeper#129).
        added_runs = self.base / "added-runs"
        self.commit("tests/test_flaky.py", "b", "# A note b adds.\n" + self.main_module())
        self.commit("tests/test_flaky.py", "a", self.adding(added_runs))
        ids = self.add("b", "a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        test = "test_flaky.Flaky.test_added"
        self.assertIn(f"{test} passed alone, but origin/main has no such test", log)
        self.assertIn(f"blaming {ids[1]} (Add tests/test_flaky.py), which adds {test}; sending it back and gating the "
                      "other 1 at once instead of bisecting", log)
        self.assertNotIn("fail together", log)
        entries = [self.state(identifier) for identifier in ids]
        self.assertEqual([entry["state"] for entry in entries], ["landed", "failed"])
        self.assertIn(f"{test}, a test this entry adds, failed the gate", entries[1]["why"])
        self.assertEqual(self.tracked, [])
        self.assertTrue(all("flakes" not in entry for entry in entries))

    def test_an_added_test_that_two_entries_define_blames_neither_and_bisects(self):
        # b builds on a and changes the module again, so both tips define the new test: the worker cannot tell which
        # entry adds it, and it bisects rather than send back either.
        added_runs = self.base / "added-runs"
        self.commit("tests/test_flaky.py", "a", self.adding(added_runs))
        self.commit("tests/test_flaky.py", "b", (self.repo / "tests/test_flaky.py").read_text() + "# b's note\n",
                    start="a")
        ids = self.add("a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        test = "test_flaky.Flaky.test_added"
        self.assertIn(f"{test} passed alone, but origin/main has no such test", log)
        self.assertIn(f"{test}, which the batch adds, is added by 2 entries of the batch's 2 that the worker can tell, so "
                      "no commit is blamed: bisecting", log)
        self.assertNotIn("blaming", log)
        self.assertNotIn("flaky:", log)
        self.assertEqual(self.tracked, [])
        self.assertTrue(all("flakes" not in self.state(identifier) for identifier in ids))

    def test_an_old_flake_beside_a_test_the_batch_adds_is_filed_and_the_batch_bisects_blaming_no_commit(self):
        # Both tests fail the gate and pass alone. The old one is a flake, filed as ever; the added one is none. No
        # one entry explains both, so none is blamed and the batch bisects (owner's decision of 2026-11-07,
        # vocaro/queuekeeper#88).
        added_runs, added_plan = self.base / "added-runs", self.base / "added-plan"
        self.plan.write_text("F")
        added_plan.write_text("F")
        self.commit("b", "b")
        self.commit("tests/test_added.py", "a", FLAKY_MODULE.format(runs=str(added_runs), plan=str(added_plan)))
        ids = self.add("b", "a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        test = "test_added.Flaky.test_sometimes"
        self.assertIn(f"{test} passed alone, but origin/main has no such test, as the batch adds it, so it is no flake "
                      "and no issue is filed", log)
        self.assertIn(f"flaky: {self.TEST} failed the gate at", log)
        self.assertNotIn(f"flaky: {test}", log)
        self.assertIn(f"every failed test passed alone, but the batch reaches {test}, which the batch adds, so "
                      "origin/main has no such test: bisecting", log)
        self.assertIn("2 commits fail together: next the oldest 1", log)
        self.assertNotIn("blaming", log)
        [tracked] = self.tracked
        self.assertEqual(tracked["test"], self.TEST)
        self.assertIn("it also adds a failed test that passed alone, which is no flake", tracked["outcome"])
        for identifier in ids:
            self.assertEqual([flake["test"] for flake in self.state(identifier)["flakes"]], [self.TEST])

    def test_a_flake_of_a_test_origin_main_has_is_still_filed_when_the_batch_adds_other_tests(self):
        # The existing-test side of vocaro/queuekeeper#129: a batch that adds a test module of its own, which passes,
        # still files the old test's flake and lands.
        self.plan.write_text("F")
        self.commit("tests/test_more.py", "a", "import unittest\n\n\nclass More(unittest.TestCase):\n"
                                              "    def test_more(self):\n        pass\n")
        [identifier] = self.add("a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertNotIn("origin/main has no such test", log)
        self.assertIn(f"flaky: {self.TEST} failed the gate at", log)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "landed")
        self.assertEqual([flake["test"] for flake in entry["flakes"]], [self.TEST])
        [tracked] = self.tracked
        self.assertEqual(tracked["test"], self.TEST)

    def test_a_lone_entry_whose_failure_is_real_stops_at_the_first_real_rerun(self):
        self.enterContext(patch.object(mq, "RERUNS", 2))
        self.plan.write_text("FF")
        self.commit("docs/a.md", "a", "The wrongword\n")
        [identifier] = self.add("a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertEqual(log.count("so the failure is real"), 1)
        self.assertNotIn("blaming", log)
        self.assertEqual(self.state(identifier)["state"], "failed")

    LOADED = (70.0, 99.0, 75.0)

    def rejected(self, *commits):
        """The why of the one entry added, a lone real failure of TEST, committed as commits say."""
        self.plan.write_text("FF")
        for number, (path, *content) in enumerate(commits):
            self.commit(path, f"branch-{number}", *content)
        [identifier] = self.add(*[f"branch-{number}" for number in range(len(commits))])
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed")
        # The gate, the one rerun that confirmed it, and the run on origin/main, which passes.
        self.assertEqual(self.runs_of_the_test(), 3)
        return entry["why"]

    def test_a_rejection_on_a_loaded_host_in_a_file_the_entry_does_not_touch_says_so(self):
        self.load_of.return_value = self.LOADED
        why = self.rejected(("docs/a.md", "The word\n"))
        self.assertIn("the queue's lanes fail on this commit on top of origin/main: fix it and add it again. While gate "
                      "ran on this Mac, the one-minute load was highest 70, last 70 over 1 reading, and the CPU was at most "
                      "99% busy. Both count the lane's own work", why)
        self.assertNotIn("busy limit", why)
        self.assertIn(f"This entry changes none of the modules or direct imports of the failed tests {self.TEST}. "
                      "Their failure output names no changed path. Whether the tests read other changed files is unknown", why)

    def test_a_rejection_names_changed_source_reported_by_a_test_that_reads_it(self):
        source = "src/python/fixturelib/deeper.py"
        (self.repo / "tests/test_flaky.py").write_text(f"""import pathlib, unittest

class Flaky(unittest.TestCase):
    def test_sometimes(self):
        with pathlib.Path({str(self.runs)!r}).open("a") as runs:
            runs.write("x")
        source = pathlib.Path({source!r})
        self.assertNotIn("broken", source.read_text(), f"source check: {{source}}:1")
""")
        run(self.repo, "git", "commit", "-qam", "Check the source without importing it")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        why = self.rejected((source, "DEPTH = 'broken'\n"))
        self.assertIn(f"The failure output for {self.TEST} names {source}, which this entry changes", why)
        self.assertNotIn("changes none", why)

    def test_a_rejection_that_changes_the_failing_tests_file_names_it(self):
        changed = (self.repo / "tests/test_flaky.py").read_text() + "# changed\n"
        why = self.rejected(("tests/test_flaky.py", changed))
        self.assertIn(f"This entry changes tests/test_flaky.py, a file of the failed tests {self.TEST}", why)
        self.assertNotIn("changes no file", why)

    def test_a_rejection_names_the_docs_lane_whose_tests_the_gate_ran(self):
        # vocaro/queuekeeper#694: beside code the gate runs that lane's tests, and the rejection still names the lane.
        config = self.config()
        gate = config["lanes"]["gate"]["command"]
        config["lanes"]["guide-check"] = {"command": [*gate[:gate.index("unittest") + 1], "-s", "tests", "test_flaky"]}
        config["queue"] = {**config.get("queue", {}), "unread": {"paths": {
            "guide.txt": {"why": "only test_flaky reads it", "lanes": ["guide-check"]}}}}
        self.publish(config)
        self.commit("guide.txt", "both", "guide\n")
        self.commit("src/python/fixturelib/deeper.py", "both", "DEPTH = 2\n", start="both")
        self.plan.write_text("FF")
        [identifier] = self.add("both")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed")
        self.assertIn("the gate runs the tests of guide-check", said.getvalue())
        self.assertNotIn("guide-check on ", said.getvalue())
        self.assertIn("The gate runs the guide-check lane for the documents this entry changes, and its tests are among "
                      "those that failed", entry["why"])

    def test_a_rejection_that_changes_a_file_the_failing_test_imports_names_it(self):
        why = self.rejected(("src/python/fixturelib/helper.py", "from . import deeper\nVALUE = 1  # changed\n"))
        self.assertIn(f"This entry changes src/python/fixturelib/helper.py, a file of the failed tests {self.TEST}", why)
        self.assertNotIn("changes no file", why)

    def test_a_rejection_says_plainly_that_the_load_could_not_be_read(self):
        for name, setting in (("raises", {"side_effect": mq.remote.Unavailable("gone")}),
                              ("empty", {"return_value": (None, None, None), "side_effect": None})):
            with self.subTest(name):
                self.runs.unlink(missing_ok=True)
                self.load_of.configure_mock(**setting)
                why = self.rejected(("docs/a.md", f"The word {name}\n"))
                self.assertIn("While gate ran on this Mac, the one-minute load could not be read, and the CPU busy share "
                              "could not be read.", why)
                self.assertNotIn("highest", why)

    def test_a_rejection_of_a_gate_the_farm_mac_ran_says_that_macs_load_and_never_this_macs(self):
        readable = lambda host: (12.0, 40.0, 75.0) if host == "fake-mac" else self.LOADED
        self.load_of.side_effect = readable
        with self.farm_mac(): why = self.rejected(("docs/a.md", "The word\n"))
        self.assertIn("While gate ran on fake-mac, the one-minute load was highest 12, last 12 over 1 "
                      "reading, and the CPU was at most 40% busy. Both count the lane's own work", why)
        self.assertNotIn("highest 70", why)

    def test_a_rejection_from_a_farm_mac_that_cannot_be_read_does_not_say_this_macs_load(self):
        def reading(host):
            if host == "fake-mac": raise mq.remote.Unavailable("gone")
            return self.LOADED
        self.load_of.side_effect = reading
        with self.farm_mac(): why = self.rejected(("docs/a.md", "The word\n"))
        self.assertIn("While gate ran on fake-mac, the one-minute load could not be read", why)
        self.assertNotIn("highest", why)
        self.assertNotIn("this Mac", why)

    def test_a_rejection_says_plainly_when_the_tests_module_cannot_be_found(self):
        with patch.object(mq, "imported_files", return_value=None):
            why = self.rejected(("docs/a.md", "The word\n"))
        self.assertIn(f"{self.TEST} failed. The module of {self.TEST} cannot be found, so whether this entry changes their "
                      "files is unknown", why)
        self.assertNotIn("changes no file", why)

    def test_a_rejection_whose_commits_cannot_be_read_says_so_and_is_still_a_rejection(self):
        with patch.object(mq.Worker, "changed_by", side_effect=RuntimeError("git log failed")):
            why = self.rejected(("docs/a.md", "The word\n"))
        self.assertIn("Whether this entry changes a file of the failed tests could not be determined: git log failed", why)
        self.assertNotIn("changes no file", why)

    def test_the_entry_blame_sends_back_says_the_load_and_its_own_files_and_the_rest_land(self):
        self.load_of.return_value = self.LOADED
        self.plan.write_text("FF")
        self.commit("b", "b")
        self.commit("src/python/fixturelib/helper.py", "a", "from . import deeper\nVALUE = 1  # changed\n")
        ids = self.add("b", "a")
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        entries = [self.state(identifier) for identifier in ids]
        self.assertEqual([entry["state"] for entry in entries], ["landed", "failed"])
        self.assertIn("Fix it and add it again. While gate ran on this Mac, the one-minute load was highest 70", entries[1]["why"])
        self.assertIn(f"This entry changes src/python/fixturelib/helper.py, a file of the failed tests {self.TEST}",
                      entries[1]["why"])
        self.assertNotIn("why", entries[0])

    def test_a_flake_in_a_batch_that_changes_a_file_its_module_imports_bisects_and_is_still_recorded(self):
        self.plan.write_text("F")
        self.commit("src/python/fixturelib/helper.py", "a", "from . import deeper\nVALUE = 1  # changed\n")
        self.commit("b", "b")
        ids = self.add("a", "b")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn(f"every failed test passed alone, but the batch reaches {self.TEST}, which changes "
                      "src/python/fixturelib/helper.py, which it imports: bisecting", log)
        self.assertIn("2 commits fail together: next the oldest 1", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"])
        self.assertEqual(self.runs_of_the_test(), 1 + mq.RERUNS + 2, log)
        [tracked] = self.tracked
        self.assertIn("bisected", tracked["outcome"])
        self.assertTrue(all(self.state(identifier)["flakes"][0]["test"] == self.TEST for identifier in ids))
        self.assertNotIn(f"{mq.FLAKY}:", self.main_messages())

    def test_a_file_the_tests_module_does_not_import_itself_does_not_stop_the_landing(self):
        """Only the module's own imports count: deeper.py, which helper.py imports, is not one of them."""
        self.plan.write_text("F")
        self.commit("src/python/fixturelib/deeper.py", "a", "DEPTH = 2\n")
        [identifier] = self.add("a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        self.assertIn("landing the batch", said.getvalue())
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIn(f"{mq.FLAKY}: {self.TEST}", self.tip_message())

    def test_a_host_that_does_not_settle_bisects_without_rerunning(self):
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        with self.host([self.BUSY]) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertIn(f"the failed tests are not rerun, as the host did not settle in {mq.SETTLE_LIMIT}s", said.getvalue())
        self.assertIn("2 commits fail together", said.getvalue())
        self.assertEqual(sum(slept), mq.SETTLE_LIMIT)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"])
        self.assertEqual(self.runs_of_the_test(), 3, said.getvalue())
        self.assertEqual(self.tracked, [])

    def test_more_failed_tests_than_a_flake_would_bisect_at_once(self):
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        self.add("a", "b")
        with patch.object(mq, "RERUN_MOST", 0), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertIn("gate failed 1 tests, more than the 0 a flake would: bisecting", said.getvalue())
        self.assertEqual(self.runs_of_the_test(), 3)
        self.assertEqual(self.pressure.call_count, 0)

    def test_a_gate_with_an_option_a_rerun_does_not_know_bisects_and_says_why(self):
        """A qk unittest option with no role keeps its gate from flake reruns, but never silently (#259)."""
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        with patch.dict(mq.RERUN_OPTIONS), contextlib.redirect_stdout(io.StringIO()) as said:
            del mq.RERUN_OPTIONS["-v"]
            self.assertEqual(self.work(), 0)
        log = said.getvalue()
        self.assertIn("gate's qk unittest command cannot be rerun one test at a time, as it has -v, an option of qk "
                      "unittest that a rerun of one test does not know: its failed tests are not rerun alone", log)
        self.assertIn("2 commits fail together", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"])
        self.assertEqual(self.tracked, [])

    def test_a_gate_that_is_not_eng_unittest_bisects_at_once_as_before(self):
        config = self.config()
        config["lanes"]["gate"] = {"command": ["python3", "lane.py", str(self.counter), str(self.status)]}
        self.publish(config)
        self.commit("a", "a"); self.commit("bad", "bad")
        ids = self.add("a", "bad")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "failed"])
        self.assertNotIn("rerun", said.getvalue())
        self.assertEqual(self.pressure.call_count, 0)
        self.assertEqual(self.tracked, [])


UNITTEST_LOG = """queue: 12:00:00 gate on abc
== test_a.A.test_fine: OK (1 tests, 0.4s)
test_fine (test_a.A.test_fine) ... ok
== test_b.B: FAILED (failures=1, errors=1) (3 tests, 2.0s)
test_one (test_b.B.test_one) ... FAIL
test_two (test_b.B.test_two) ... ERROR
======================================================================
FAIL: test_one (test_b.B.test_one)
----------------------------------------------------------------------
AssertionError
======================================================================
ERROR: test_two (test_b.B.test_two) (case=1)
----------------------------------------------------------------------
RuntimeError
== test_c: FAILED (failures=1) (1 tests, 1.0s)
FAIL: test_old (test_c.C)
----------------------------------------------------------------------
queuekeeper unittest: 5 tests (0 skipped) in 3 processes, 4 at a time, 3.4s: FAILED: test_b.B (FAILED (failures=1, errors=1), status 1), test_c (FAILED (failures=1), status 1)
"""


class FlakyRerunsByBareWord(FlakyReruns):
    """A gate whose command is the bare qk, in a project with no launcher, reruns its failed tests alone by the
    worker's toolkit too, as its gate ran (vocaro/queuekeeper#340)."""

    def setUp(self):
        super().setUp()
        config = self.config()
        config["lanes"]["gate"]["command"] = ["qk", "unittest", "-s", "tests", "-v"]
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "rm", "-q", "scripts/qk")
        run(self.repo, "git", "commit", "-qam", "Gate by the bare qk with no launcher")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        installed_qk_refuses(self)


# Only the first case runs again by the bare word: the rest cover what the worker does with a rerun's verdict.
for _name in [name for name in dir(FlakyReruns) if name.startswith("test_")
              and name != "test_a_test_that_fails_once_and_passes_alone_lands_the_batch_after_a_settle_and_is_recorded"]:
    setattr(FlakyRerunsByBareWord, _name, None)


class FlakyParts(unittest.TestCase):
    """The parts of #231's reruns alone: the failed tests a log names, the rerun's command, a test module's imports and
    the tracker, which a fake gh stands in for."""

    def test_the_failed_tests_are_read_from_each_failed_process_output(self):
        self.assertEqual(mq.failed_tests(UNITTEST_LOG), (["test_b.B.test_one", "test_b.B.test_two", "test_c.C.test_old"], None))

    def test_failure_blocks_exclude_passing_process_output_and_lines_after_the_verdict(self):
        log = UNITTEST_LOG.replace("test_fine (test_a.A.test_fine) ... ok", "src/passed.py:1") \
                          .replace("AssertionError", "AssertionError: src/read.py:7")
        log += "src/after.py:2\n"
        failures, why = mq.unittest_failures(log)
        self.assertIsNone(why)
        [block] = failures["test_b.B.test_one"]
        self.assertIn("src/read.py:7", block)
        self.assertNotIn("RuntimeError", block)
        output = "\n".join(block for blocks in failures.values() for block in blocks)
        self.assertNotIn("src/passed.py", output)
        self.assertNotIn("src/after.py", output)

    def test_a_log_whose_failure_cannot_be_rerun_alone_names_why(self):
        summary = UNITTEST_LOG.splitlines()[-1]
        cases = {
            "its log has no qk unittest summary": UNITTEST_LOG.replace(summary, "FAILED"),
            "qk unittest's verdict is OK": UNITTEST_LOG.replace(summary.split("s: ", 1)[1], "OK"),
            "qk unittest also left tests unmeasured": UNITTEST_LOG.replace(summary, summary + "; UNMEASURED: test_d (timed out after 1800s)"),
            "test_c ran 0 of 1 tests": UNITTEST_LOG.replace("test_c (FAILED (failures=1), status 1)", "test_c (ran 0 of 1 tests)"),
            "the output of test_c names no failed test": UNITTEST_LOG.replace("FAIL: test_old (test_c.C)", "Segmentation fault"),
            "test_c did not load": UNITTEST_LOG.replace("FAIL: test_old (test_c.C)", "ERROR: test_c (unittest.loader._FailedTest.test_c)"),
        }
        for why, log in cases.items():
            with self.subTest(why=why):
                self.assertEqual(mq.failed_tests(log), (None, why))

    def test_a_path_is_named_only_whole_and_with_a_directory_or_a_plugin(self):
        for output in ("docs/a.md:3: misspelling wrongword", "see docs/a.md.", "'docs/a.md'", "(docs/a.md)"):
            with self.subTest(output=output):
                self.assertTrue(mq.named_in("docs/a.md", output))
        # Negative controls: a longer path or name around it, and a bare word.
        for path, output in (("docs/a.md", "docs/a.mdx:1:"), ("docs/a.md", "old/docs/a.md:1:"),
                             ("docs/a.md", "docs/a.md.orig:1:"), ("a", "a failure"), ("README", "README:1:")):
            with self.subTest(path=path, output=output):
                self.assertFalse(mq.named_in(path, output))

    def test_the_rerun_keeps_the_suites_options_and_names_its_own_test(self):
        own = ["python3", "scripts/qk", "unittest", "-s", "tests", "--split", "test", "-v"]
        self.assertEqual(mq.rerun_command(own), ["python3", "scripts/qk", "unittest", "-s", "tests", "--split", "test", "-j", "1", "-v"])
        self.assertEqual(mq.rerun_command(["qk", "unittest", "-p", "test_x*.py", "-j", "8", "-k", "slow", "--timeout=60",
                                           "-t", ".", "test_x.Selected"]),
                         ["qk", "unittest", "-p", "test_x*.py", "--timeout=60", "-t", ".", "-j", "1", "-v"])
        batched = ["qk", "unittest", "--split", "class", "--batch-size", "4"]
        self.assertEqual(mq.rerun_command(batched + ["-j", "8"]), batched + ["-j", "1", "-v"])
        # One test alone has nothing to stop early: a gate's --fail-fast stays with the gate.
        self.assertEqual(mq.rerun_command(batched + ["-j", "8", "--fail-fast"]), batched + ["-j", "1", "-v"])
        # Negative controls: a lane that is not qk unittest, an option the rerun cannot carry, a value left out.
        for command in (["python3", "lane.py"], ["python3", "scripts/qk", "apple", "xctest"], ["python3", "-m", "unittest"],
                        ["python3", "scripts/qk", "unittest", "--failfast"], ["python3", "scripts/qk", "unittest", "-s"],
                        None, "python3 scripts/qk unittest"):
            with self.subTest(command=command):
                self.assertIsNone(mq.rerun_command(command))
        self.assertEqual([mq.rerun_unread(command) for command in (["python3", "lane.py"], None, ["qk", "unittest", "-v"])],
                         [None, None, None])
        self.assertEqual(mq.rerun_unread(["qk", "unittest", "--failfast"]),
                         "it has --failfast, an option of qk unittest that a rerun of one test does not know")
        self.assertEqual(mq.rerun_unread(["qk", "unittest", "-s"]), "its -s has no value")
        self.assertEqual(mq.rerun_unread(["qk", "unittest", "--verbose=1"]),
                         "it gives --verbose, which takes no value, a value")

    def test_the_rerun_reads_every_option_of_qk_unittest_by_its_role(self):
        """Each option the runner's own parser defines, a new one too, is kept or dropped by its role, so none can
        turn flake reruns off unseen (#259)."""
        base = ["qk", "unittest"]
        for action in mq.parallel.unittest_options():
            if not action.option_strings: continue
            role = mq.parallel.UNITTEST_ROLES[action.dest]
            for option in action.option_strings:
                given = [option] if action.nargs == 0 else [option, str((action.choices or ["4"])[0])]
                with self.subTest(option=option, role=role):
                    kept = given if role in ("suite", "shape") else []
                    self.assertEqual(mq.rerun_command(base + given + ["test_a.A"]), base + kept + ["-j", "1", "-v"])

    def test_a_group_counts_as_its_one_eng_unittest_lane(self):
        suite = {"command": ["python3", "scripts/qk", "unittest", "-s", "tests", "-p", "test_a*.py"]}
        other = {"command": ["swift", "test"]}
        lanes = {"suite": suite, "suite2": suite, "other": other, "plain": suite,
                 "gate": {"parallel": ["suite", "other"]}, "two": {"parallel": ["suite", "suite2"]},
                 "none": {"parallel": ["other"]}}
        self.assertEqual(mq.unittest_member(lanes, "gate"), "suite")
        self.assertEqual(mq.unittest_member(lanes, "plain"), "plain")
        self.assertEqual(mq.unittest_lanes({"lanes": lanes, "queue": {"lanes": ["gate"]}}), {"gate": ("tests", ["test_a*.py"])})
        # Negative controls: two such lanes, none, and no lane at all give no one lane to rerun.
        for lane in ("two", "none", "gone"):
            with self.subTest(lane=lane):
                self.assertIsNone(mq.unittest_member(lanes, lane))

    def test_a_test_modules_files_are_itself_and_the_projects_files_it_imports_directly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = {"tests/test_x.py": "import os\nfrom pkg import a\nimport pkg.b as bb\n"
                                        "def later():\n    from pkg.c import thing\n",
                     "tests/suite/__init__.py": "", "tests/suite/test_y.py": "from . import helper\nfrom .more import x\n",
                     "tests/suite/helper.py": "", "tests/suite/more.py": "x = 1\n",
                     "src/python/pkg/__init__.py": "", "src/python/pkg/a.py": "from pkg import d\n",
                     "src/python/pkg/b.py": "", "src/python/pkg/c.py": "thing = 1\n", "src/python/pkg/d.py": ""}
            for name, body in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(body)
            self.assertEqual(mq.imported_files(root, root / "tests", "test_x.X.test_one"),
                             ["src/python/pkg/__init__.py", "src/python/pkg/a.py", "src/python/pkg/b.py",
                              "src/python/pkg/c.py", "tests/test_x.py"])
            self.assertEqual(mq.imported_files(root, root / "tests", "suite.test_y.Y.test_two"),
                             ["tests/suite/__init__.py", "tests/suite/helper.py", "tests/suite/more.py",
                              "tests/suite/test_y.py"])
            self.assertIsNone(mq.imported_files(root, root / "tests", "test_missing.X.test_one"))

    def test_a_test_is_added_when_origin_main_lacks_its_module_or_its_method_and_never_when_it_cannot_tell(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            old = "import unittest\n\n\nclass X(unittest.TestCase):\n    def test_old(self):\n        pass\n"
            (root / "tests/test_x.py").write_text(old)
            run(root, "git", "init", "-q")
            run(root, "git", "add", ".")
            run(root, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "base")
            base = run(root, "git", "rev-parse", "HEAD")
            (root / "tests/test_x.py").write_text(old + "\n    def test_new(self):\n        pass\n\n\n"
                                                  "class Y(X):\n    pass\n")
            (root / "tests/test_y.py").write_text(old)
            added = lambda test: mq.added_test(root, root / "tests", test, base)
            self.assertIsNone(added("test_x.X.test_old"))
            self.assertEqual(added("test_x.X.test_new"), ("tests/test_x.py", ["X", "test_new"]))
            self.assertEqual(added("test_y.X.test_old"), ("tests/test_y.py", ["X", "test_old"]))
            # A test a base class gives is not in its class's own body, so whether main has it is not told.
            self.assertIsNone(added("test_x.Y.test_old"))
            self.assertIsNone(added("test_missing.X.test_old"))
            self.assertIsNone(mq.added_test(root, root / "tests", "test_x.X.test_new", "0" * 40))

    FLAKE = {"test": "test_b.B.test_one", "commit": "c" * 40, "gateLog": "/logs/gate.log",
             "rerunLogs": ["/logs/rerun-1.log", "/logs/rerun-2.log"], "outcome": "The batch landed.", "mac": "fixture-mac"}

    def gh(self, answers):
        """A fake gh: each call's answer by its first two words, recorded in calls."""
        calls = []
        def gh(*arguments):
            calls.append(arguments)
            code, out, err = answers[" ".join(arguments[:2])]
            return subprocess.CompletedProcess(["gh", *arguments], code, out, err)
        return gh, calls

    def test_the_tracker_comments_on_the_open_issue_that_names_the_test(self):
        gh, calls = self.gh({"issue list": (0, json.dumps([{"number": 230, "url": "https://x/issues/230", "title": "t"}]), ""),
                             "issue comment": (0, "https://x/issues/230#c\n", "")})
        self.assertEqual(mq.hardening(Path("."), self.FLAKE, gh), ("https://x/issues/230", None))
        self.assertEqual([call[:2] for call in calls], [("issue", "list"), ("issue", "comment")])
        self.assertIn('"test_one" in:title,body,comments', calls[0])
        self.assertEqual(calls[1][2], "230")
        body = calls[1][calls[1].index("--body") + 1]
        for said in ("`test_b.B.test_one`", "passed alone 2 of 2 times", "The batch landed.", "`/logs/gate.log`",
                     "`/logs/rerun-2.log`", "fixture-mac", "Recorded by the merge queue"):
            self.assertIn(said, body)

    def test_the_tracker_files_a_hardening_issue_when_none_names_the_test(self):
        gh, calls = self.gh({"issue list": (0, "[]", ""), "issue create": (0, "https://x/issues/240\n", "")})
        self.assertEqual(mq.hardening(Path("."), self.FLAKE, gh), ("https://x/issues/240", None))
        self.assertEqual([call[:2] for call in calls], [("issue", "list"), ("issue", "create")])
        self.assertEqual(calls[1][calls[1].index("--title") + 1], "Harden the flaky test test_one (test_b.B)")

    def test_the_issue_says_when_the_runs_differed_in_python_and_calls_the_test_flaky_only_when_they_did_not(self):
        for pythons, said, absent in (
                ({"failed": ["3.14.11"], "passed": ["3.15.2"]}, "it failed only under Python 3.14.11 and passed only under "
                 "3.15.2, so these runs alone do not show that it is flaky", ", so it is flaky"),
                (None, "2 times on that commit, so it is flaky. The batch landed.", "Python")):
            with self.subTest(pythons=pythons):
                gh, calls = self.gh({"issue list": (0, "[]", ""), "issue create": (0, "https://x/issues/240\n", "")})
                mq.hardening(Path("."), {**self.FLAKE, **({"pythons": pythons} if pythons else {})}, gh)
                body = calls[1][calls[1].index("--body") + 1]
                self.assertIn(said, body)
                self.assertNotIn(absent, body)

    @staticmethod
    def block(test, where, said, frames=1):
        return ("=" * 70 + f"\nFAIL: {test} ({where})\n" + "-" * 70 + "\nTraceback (most recent call last):\n"
                + "".join(f'  File "/x/tests/test_b.py", line {line}, in {test}\n    step()\n' for line in range(frames))
                + f"AssertionError: {said}\n\n")

    def gate_log(self, text):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        (folder / "gate.log").write_text(text)
        return {**self.FLAKE, "gateLog": str(folder / "gate.log")}

    def test_the_issue_quotes_the_tests_first_failure_from_the_gate_log(self):
        # vocaro/queuekeeper#128: the logs the queue names are later pruned, so the issue quotes the failure itself.
        flake = self.gate_log("== test_b: FAILED (3 tests, 1.0s)\n" + self.block("test_two", "test_b.B.test_two", "other")
                              + self.block("test_one", "test_b.B.test_one", "first ```fenced``` 1 != 2")
                              + self.block("test_one", "test_b.B.test_one", "second") + "-" * 70 + "\nRan 3 tests\n")
        for answers in ({"issue list": (0, "[]", ""), "issue create": (0, "https://x/issues/240\n", "")},
                        {"issue list": (0, json.dumps([{"number": 230, "url": "u", "title": "t"}]), ""),
                         "issue comment": (0, "u#c\n", "")}):
            with self.subTest(answers=list(answers)[1]):
                gh, calls = self.gh(answers)
                mq.hardening(Path("."), flake, gh)
                body = calls[1][calls[1].index("--body") + 1]
                self.assertIn("````\nFAIL: test_one (test_b.B.test_one)\n", body)
                self.assertIn("AssertionError: first ```fenced``` 1 != 2\n````\n", body)
                self.assertIn(f"- Gate log: `{flake['gateLog']}`", body)
                for absent in ("AssertionError: second", "AssertionError: other", "Ran 3 tests"):
                    self.assertNotIn(absent, body)

    def test_a_long_failure_keeps_its_heading_and_its_end_within_the_limit(self):
        log = self.block("test_one", "test_b.B.test_one", "the end " + "x" * 900, frames=200)
        quoted = mq.flake_failure(log, "test_b.B.test_one")
        self.assertLessEqual(sum(len(line) + 1 for line in quoted), mq.FAILURE_EXCERPT_LIMIT)
        self.assertEqual(quoted[0], "FAIL: test_one (test_b.B.test_one)")
        self.assertRegex(quoted[1], r"^\[\.\.\. \d+ lines left out \.\.\.\]$")
        self.assertTrue(quoted[-1].startswith("AssertionError: the end x") and quoted[-1].endswith("..."), quoted[-1])
        self.assertEqual(len(quoted[-1]), mq.FAILURE_LINE_LIMIT)
        self.assertEqual(mq.flake_failure(log, "test_b.B.test_two"), [])

    def test_the_issue_shows_no_home_folder_and_no_token(self):
        token = "ghp_" + "a" * 36
        flake = {**self.gate_log(self.block("test_one", "test_b.B.test_one",
                                            f"https://me:hunter2@example.com/x {token} Authorization: Bearer {'b' * 20} 1 != 2 HOME=/Users/someone: x")),
                 "rerunLogs": ["/Users/someone/Development/x/rerun.log"]}
        gh, calls = self.gh({"issue list": (0, "[]", ""), "issue create": (0, "https://x/issues/240\n", "")})
        mq.hardening(Path("."), flake, gh)
        body = calls[1][calls[1].index("--body") + 1]
        for absent in ("someone", "hunter2", token, "b" * 20): self.assertNotIn(absent, body)
        self.assertIn("- Rerun: `~/Development/x/rerun.log`", body)
        self.assertIn("https://[removed]@example.com/x [removed] Authorization: Bearer [removed] 1 != 2 HOME=~: x", body)

    def test_an_issue_with_no_failure_to_quote_says_so(self):
        for flake in (self.FLAKE, self.gate_log("no failure here\n")):
            with self.subTest(log=flake["gateLog"]):
                gh, calls = self.gh({"issue list": (0, "[]", ""), "issue create": (0, "https://x/issues/240\n", "")})
                mq.hardening(Path("."), flake, gh)
                self.assertIn("named no `FAIL:` or `ERROR:` block", calls[1][calls[1].index("--body") + 1])

    def test_a_tracker_gh_cannot_reach_is_said_and_stops_nothing(self):
        for answers, why in (({"issue list": (1, "", "boom\n")}, "gh issue list failed: boom"),
                             ({"issue list": (0, "not json", "")}, "gh issue list printed no issue list"),
                             ({"issue list": (0, json.dumps([{"number": 1, "url": "u"}]), ""), "issue comment": (1, "", "no\n")},
                              "gh issue comment on u failed: no"),
                             ({"issue list": (0, "[]", ""), "issue create": (1, "", "denied\n")}, "gh issue create failed: denied")):
            with self.subTest(why=why):
                gh, _ = self.gh(answers)
                url, said = mq.hardening(Path("."), self.FLAKE, gh)
                self.assertIsNone(url)
                self.assertTrue(said.startswith(why), said)


    def test_gh_gets_git_credentials_token_only_when_it_has_no_login_of_its_own(self):
        # vocaro/queuekeeper#544: a fake token, never a real one.
        def runner(auth, filled):
            calls = []
            def run(command, **kwargs):
                calls.append(command)
                if command[:3] == ["gh", "auth", "status"]: return subprocess.CompletedProcess(command, auth, "", "")
                return subprocess.CompletedProcess(command, filled[0], filled[1], "")
            return run, calls
        token = "username=x\npassword=fake-token\n"
        for environ, auth, filled, expected, asked in (
                ({"GH_TOKEN": "t"}, 1, (0, token), ("environment", None), []),
                ({}, 0, (0, token), ("gh", None), [["gh", "auth", "status"]]),
                ({}, 1, (0, token), ("git credential", "fake-token"), [["gh", "auth", "status"], ["git", "credential", "fill"]]),
                ({}, 1, (1, ""), (None, None), [["gh", "auth", "status"], ["git", "credential", "fill"]]),
                ({}, 1, (0, "username=x\n"), (None, None), [["gh", "auth", "status"], ["git", "credential", "fill"]])):
            with self.subTest(environ=environ, auth=auth, filled=filled):
                run, calls = runner(auth, filled)
                self.assertEqual(mq.gh_login(Path("."), run, environ), expected)
                self.assertEqual(calls, asked)

    def test_the_token_reaches_gh_only_in_its_environment(self):
        seen = []
        def run(command, **kwargs):
            seen.append(kwargs["env"].get("GH_TOKEN"))
            return subprocess.CompletedProcess(command, 0, "", "")
        with patch.object(mq.subprocess, "run", run):
            gh = mq.gh_runner(Path("."), lambda checkout: ("git credential", "fake-token"))
            gh("issue", "list")
            gh("issue", "list")
        self.assertEqual(seen, ["fake-token", "fake-token"])
        with patch.object(mq.subprocess, "run", run), patch.dict(os.environ, {}, clear=False):
            seen.clear()
            mq.gh_runner(Path("."), lambda checkout: ("gh", None))("issue", "list")
        self.assertEqual(seen, [os.environ.get("GH_TOKEN")])

    def test_land_warns_when_no_source_gives_gh_a_login(self):
        with patch.object(mq.shutil, "which", return_value="/usr/bin/gh"):
            self.assertEqual(mq.login_warning(Path("."), lambda checkout: (None, None)), mq.NO_GH_LOGIN)
            self.assertIsNone(mq.login_warning(Path("."), lambda checkout: ("gh", None)))
        with patch.object(mq.shutil, "which", return_value=None):
            self.assertIsNone(mq.login_warning(Path("."), lambda checkout: (None, None)))

    def test_a_login_failure_names_the_way_out(self):
        gh, _ = self.gh({"issue list": (1, "", "error: authentication required\n")})
        self.assertIn("gh auth login", mq.hardening(Path("."), self.FLAKE, gh)[1])


# A lane that is no qk unittest: its own runner, which writes JUnit XML into the lane's results folder and reruns the
# one test it is given (vocaro/queuekeeper#109).
JUNIT_LANE = """import os, pathlib, sys
from xml.sax.saxutils import quoteattr

RUNS, PLAN = pathlib.Path({runs!r}), pathlib.Path({plan!r})


def sometimes():
    done = len(RUNS.read_text()) if RUNS.exists() else 0
    RUNS.write_text("x" * (done + 1))
    plan = PLAN.read_text() if PLAN.exists() else ""
    return plan[done:done + 1] != "F"


TESTS = {{"suite.Flaky.sometimes": sometimes, "suite.Flaky.steady": lambda: True}}
chosen = sys.argv[1:] or list(TESTS)
passed = {{name: TESTS[name]() for name in chosen}}
for name, ok in passed.items(): print(("ok " if ok else "FAILED ") + name)
folder = os.environ.get("QUEUEKEEPER_RESULTS_DIR")
if folder and not sys.argv[1:]:
    cases = "".join("<testcase classname=" + quoteattr(name.rpartition(".")[0]) + " name="
                    + quoteattr(name.rpartition(".")[2]) + ">" + ("" if ok else "<failure message='planned'/>")
                    + "</testcase>" for name, ok in passed.items())
    pathlib.Path(folder).mkdir(parents=True, exist_ok=True)
    (pathlib.Path(folder) / "junit.xml").write_text("<testsuites><testsuite>" + cases + "</testsuite></testsuites>")
sys.exit(0 if all(passed.values()) else 1)
"""


class DeclaredFlakyReruns(Fixture):
    """A lane that is not qk unittest but whose failedTests name its failed tests in JUnit XML and how to rerun one
    reruns them alone before a bisect, as a qk unittest lane does (vocaro/queuekeeper#109)."""
    TEST = "suite.Flaky.sometimes"

    def setUp(self):
        super().setUp()
        self.runs, self.plan = self.base / "runs", self.base / "plan"
        (self.repo / "tests").mkdir()
        (self.repo / "tests/lane.py").write_text(JUNIT_LANE.format(runs=str(self.runs), plan=str(self.plan)))
        self.gate({"paths": ["tests/"]})

    def gate(self, failed):
        config = self.config()
        config["lanes"]["gate"] = {"command": ["python3", "tests/lane.py"], "timeout": 600, "failedTests": {
            "results": "junit.xml", "rerun": ["python3", "tests/lane.py", "{test}"], **failed}}
        if not failed: del config["lanes"]["gate"]["failedTests"]
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", ".")
        run(self.repo, "git", "commit", "-qm", "Gate on a lane of its own runner")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def runs_of_the_test(self):
        return len(self.runs.read_text()) if self.runs.exists() else 0

    def worked(self):
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        return said.getvalue()

    def test_a_failed_test_that_passes_alone_lands_the_batch_and_is_recorded(self):
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        log = self.worked()
        entries = [self.state(identifier) for identifier in ids]
        self.assertEqual([entry["state"] for entry in entries], ["landed", "landed"])
        self.assertEqual(self.runs_of_the_test(), 1 + mq.RERUNS)
        self.assertIn(f"gate failed 1 test at ", log)
        self.assertIn(f": {self.TEST}; rerunning each alone up to {mq.RERUNS} times on that commit before a bisect", log)
        self.assertIn("no commit of the batch changes a path gate's tests depend on: landing the batch", log)
        self.assertNotIn("fail together", log)
        for entry in entries:
            [flake] = entry["flakes"]
            self.assertEqual(flake["test"], self.TEST)
            self.assertEqual(len(flake["rerunLogs"]), mq.RERUNS)
            self.assertTrue(all("ok suite.Flaky.sometimes" in Path(path).read_text() for path in flake["rerunLogs"]))
        [tracked] = self.tracked
        self.assertIn("the batch landed", tracked["outcome"])

    def test_removing_the_only_failed_entry_while_the_host_settles_lets_new_work_run(self):
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        [removed] = self.add("a")
        queue, later = mq.Queue(self.repo), []
        with self.host([FlakyReruns.BUSY]) as (slept, said):
            pause = mq.pause
            def withdraw(seconds):
                pause(seconds)
                if len(slept) == 1:
                    mq.remove(queue, removed, quiet=True)
                    later.extend(self.add("b"))
            with patch.object(mq, "pause", withdraw):
                self.assertEqual(self.work(), 0)
        self.assertEqual(slept, [mq.REMOVAL_POLL])
        self.assertEqual(self.runs_of_the_test(), 2)
        self.assertEqual(self.state(removed)["state"], mq.REMOVED)
        self.assertEqual(self.state(later[0])["state"], mq.LANDED)
        self.assertIn("left the queue while the failed tests waited to run alone", said.getvalue())
        self.assertEqual(self.tracked, [])
        self.assertFalse(queue.round_file.exists())

    def test_a_batch_that_changes_a_path_its_tests_depend_on_bisects_with_the_flake_recorded(self):
        self.gate({"paths": ["tests/", "a"]})
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        log = self.worked()
        self.assertIn("every failed test passed alone, but the batch changes a, which gate's tests depend on: bisecting",
                      log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"])
        [tracked] = self.tracked
        self.assertIn("The batch was bisected, as the batch changes a", tracked["outcome"])

    def test_a_lane_that_lists_no_paths_bisects_once_its_failed_tests_pass_alone(self):
        self.gate({"paths": []})
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        self.add("a", "b")
        log = self.worked()
        self.assertIn("gate's failedTests list no paths its tests depend on, so any change may reach them: bisecting", log)

    def test_a_failed_test_that_passes_and_fails_alone_gates_the_batch_again(self):
        self.plan.write_text("F.F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        log = self.worked()
        self.assertIn("so no commit is blamed: gating the batch again", log)
        self.assertNotIn("fail together", log)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"])
        self.assertEqual(self.runs_of_the_test(), 3 + 1)
        self.assertEqual(len(self.tracked), 1)

    def test_a_failure_a_rerun_confirms_sends_the_lone_entry_back(self):
        self.plan.write_text("FF")
        self.commit("a", "a")
        [identifier] = self.add("a")
        log = self.worked()
        self.assertIn(f"{self.TEST} failed again alone, on rerun 1 (exit 1), so the failure is real", log)
        self.assertEqual(self.runs_of_the_test(), 2)
        entry = self.state(identifier)
        self.assertNotEqual(entry["state"], "landed")
        self.assertNotIn("flakes", entry)
        self.assertEqual(self.tracked, [])

    def test_a_lane_without_failed_tests_bisects_as_before(self):
        # The negative control: the same lane, failing the same way, with no failedTests, reruns nothing.
        self.gate({})
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        self.add("a", "b")
        log = self.worked()
        self.assertNotIn("rerunning each alone", log)
        self.assertEqual(self.tracked, [])


# A lane of LanesAfterAFlake, NAME, whose one test `rerun` runs alone. RAN gets NAME for each whole run. The test fails
# always when the tree has breaks-NAME, and only in a whole run, as a flake does, when BASE has flake-NAME, which one
# run uses up and which also names a tracked file for that run to change.
STEP = """import os, sys

BASE, name, alone = {base!r}, sys.argv[1], len(sys.argv) > 2
broken = os.path.exists(f"breaks-{{name}}")
if not alone:
    with open(os.path.join(BASE, "ran"), "a") as ran: ran.write(name + "\\n")
    once = os.path.join(BASE, f"flake-{{name}}")
    if os.path.exists(once):
        with open(once) as marker: changes = marker.read()
        if changes:
            with open(changes, "w") as tracked: tracked.write("left by the flake")
        os.unlink(once)
        broken = True
    folder = os.environ["QUEUEKEEPER_RESULTS_DIR"]
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "junit.xml"), "w") as report:
        report.write(f"<testsuite><testcase classname='step' name='{{name}}'>"
                     + ("<failure/>" if broken else "") + "</testcase></testsuite>")
sys.exit(1 if broken else 0)
"""


class LanesAfterAFlake(Fixture):
    """A gate stops at its first failed lane. When that lane's failed tests all pass alone, the lanes after it still
    have to run and pass before the batch lands."""
    LANES = ("first", "second", "third")

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(mq, "RERUNS", 1))
        (self.repo / "step.py").write_text(STEP.format(base=str(self.base)))
        run(self.repo, "git", "add", "step.py")
        config = self.config()
        for name in self.LANES:
            config["lanes"][name] = {"command": ["python3", "step.py", name], "timeout": 600, "failedTests": {
                "results": "junit.xml", "rerun": ["python3", "step.py", name, "{test}"], "paths": ["step.py"]}}
        config["queue"].update(lanes=list(self.LANES), hookCoveredBy={"third": "all the hook runs"})
        self.publish(config, "Gate on three lanes")

    def flake(self, *lanes, changes=""):
        for name in lanes: (self.base / f"flake-{name}").write_text(changes)

    def ran(self):
        path = self.base / "ran"
        return path.read_text().split() if path.exists() else []

    def landing(self, *files):
        """The settled entries of one branch for each of files, and the worker's log."""
        for name in files: self.commit(name, name)
        ids = self.add(*files)
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        return [self.state(identifier) for identifier in ids], said.getvalue()

    def test_the_lanes_that_had_not_run_run_once_before_the_batch_lands(self):
        self.flake("first")
        entries, log = self.landing("a", "b")
        self.assertEqual([entry["state"] for entry in entries], ["landed", "landed"], log)
        self.assertEqual(self.ran(), list(self.LANES), log)
        for entry in entries:
            self.assertEqual([flake["test"] for flake in entry["flakes"]], ["step.first"])
            self.assertNotIn("partialGate", entry)
        [tracked] = self.tracked
        self.assertIn("the batch landed", tracked["outcome"])
        self.assertIn("second, third", tracked["outcome"])

    def test_a_real_failure_in_a_later_lane_blocks_the_landing_and_is_the_reason_given(self):
        self.flake("first")
        before = run(self.repo, "git", "rev-parse", "origin/main")
        [entry], log = self.landing("breaks-third")
        self.assertEqual(entry["state"], "failed", log)
        self.assertEqual(self.ran(), list(self.LANES), log)
        self.assertTrue(entry["log"].endswith("-third.log"), entry["log"])
        [tracked] = self.tracked
        self.assertEqual(tracked["test"], "step.first")
        self.assertNotIn("the batch landed", tracked["outcome"])
        self.assertIn("third", tracked["outcome"])
        [event] = events.read(mq.Queue(self.repo).directory, kinds=["test.flaky"])
        self.assertFalse(event["landed"])
        run(self.repo, "git", "fetch", "-q", "origin")
        self.assertEqual(run(self.repo, "git", "rev-parse", "origin/main"), before)

    def test_each_flake_on_the_way_is_cleared_and_the_lanes_after_the_last_still_run(self):
        self.flake("first", "second")
        [entry], log = self.landing("a")
        self.assertEqual(entry["state"], "landed", log)
        self.assertEqual(self.ran(), list(self.LANES), log)
        self.assertEqual([flake["test"] for flake in entry["flakes"]], ["step.first", "step.second"])
        self.assertEqual([tracked["test"] for tracked in self.tracked], ["step.first", "step.second"])
        self.assertTrue(all("the batch landed" in tracked["outcome"] for tracked in self.tracked))
        # Each rerun keeps a log of its own.
        self.assertEqual(len({path for flake in entry["flakes"] for path in flake["rerunLogs"]}), 2)

    def test_a_flake_and_then_a_real_failure_after_another_flake_blocks_the_landing(self):
        self.flake("first", "second")
        [entry], log = self.landing("breaks-third")
        self.assertEqual(entry["state"], "failed", log)
        self.assertEqual(self.ran(), list(self.LANES), log)

    def test_a_flake_in_the_last_lane_lands_without_running_any_lane_again(self):
        self.flake("third")
        [entry], log = self.landing("a")
        self.assertEqual(entry["state"], "landed", log)
        self.assertEqual(self.ran(), list(self.LANES), log)
        self.assertEqual([flake["test"] for flake in entry["flakes"]], ["step.third"])

    def test_a_gate_that_passes_runs_each_lane_once(self):
        [entry], log = self.landing("a")
        self.assertEqual(entry["state"], "landed", log)
        self.assertEqual(self.ran(), list(self.LANES), log)
        self.assertNotIn("flakes", entry)

    def test_a_later_lane_with_no_verdict_lands_nothing_by_itself(self):
        """The rest of the gate gives no verdict, so the batch gates again whole, as after any gate without one."""
        self.flake("first")
        gate, seen = mq.Worker.gate, []
        def unmeasured_once(worker, lanes, round_name, **options):
            seen.append([str(lane) for lane in lanes])
            if len(seen) == 2:
                log = self.base / "unmeasured.log"
                log.write_text("nothing measured\n")
                worker.failed_lane = lanes[0]
                return mq.lane_results.UNMEASURED, log
            return gate(worker, lanes, round_name, **options)
        with patch.object(mq.Worker, "gate", unmeasured_once): [entry], log = self.landing("a")
        self.assertEqual(entry["state"], "landed", log)
        self.assertEqual(seen, [list(self.LANES), ["second", "third"], list(self.LANES)], log)
        self.assertEqual(self.ran(), ["first", *self.LANES], log)
        [tracked] = self.tracked
        self.assertNotIn("the batch landed", tracked["outcome"])

    def test_a_removed_entry_stops_the_lanes_that_remain(self):
        self.flake("first")
        gate, seen = mq.Worker.gate, []
        def removing(worker, lanes, round_name, **options):
            seen.append([str(lane) for lane in lanes])
            if len(seen) == 2: mq.remove(worker.queue, worker.gating[0], quiet=True)
            return gate(worker, lanes, round_name, **options)
        with patch.object(mq.Worker, "gate", removing): [entry], log = self.landing("a")
        self.assertEqual(entry["state"], mq.REMOVED, log)
        self.assertEqual(self.ran(), ["first"], log)
        self.assertNotIn("a", self.main_files())
        self.assertIn("were stopped", self.tracked[0]["outcome"])

    def test_a_tracked_file_the_flaky_lane_left_changed_is_not_blamed_on_a_later_lane(self):
        self.flake("first", changes="lane.py")
        [entry], log = self.landing("a")
        self.assertEqual(entry["state"], "landed", log)
        self.assertEqual(self.ran(), list(self.LANES), log)

    def test_an_interrupt_of_the_lanes_that_remain_keeps_the_flakes_record(self):
        self.flake("first")
        gate, seen = mq.Worker.gate, []
        def interrupted(worker, lanes, round_name, **options):
            seen.append(lanes)
            if len(seen) == 2: raise mq.processes.Interrupted(signal.SIGTERM, "stand-in")
            return gate(worker, lanes, round_name, **options)
        self.commit("a", "a")
        [identifier] = self.add("a")
        with patch.object(mq.Worker, "gate", interrupted), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(mq.processes.Interrupted): self.work()
        self.assertNotIn("a", self.main_files())
        self.assertIn("were interrupted", self.tracked[0]["outcome"])
        self.assertEqual([flake["test"] for flake in self.state(identifier)["flakes"]], ["step.first"])

    def test_a_batch_no_flake_can_land_gates_again_before_the_lanes_that_remain(self):
        """As when a lane before the flake was reused: the landing could not keep that pass."""
        self.flake("first")
        with patch.object(mq.Worker, "whole_again", lambda worker, rest: True): [entry], log = self.landing("a")
        self.assertEqual(entry["state"], "landed", log)
        self.assertEqual(self.ran(), ["first", *self.LANES], log)
        self.assertIn("the batch gated again", self.tracked[0]["outcome"])

    def test_a_reused_or_isolated_lane_keeps_a_flake_from_landing_the_gate(self):
        worker = mq.Worker(mq.Queue(self.repo))
        self.assertFalse(worker.whole_again(["third"]))
        worker.reused_gates = {"first": {}}
        self.assertTrue(worker.whole_again(["third"]))
        worker.reused_gates, worker.gate_executions = {}, {"first": {"isolation": {"state": "x"}}}
        self.assertTrue(worker.whole_again(["third"]))
        worker.gate_executions = {}
        with patch.object(worker, "isolation_for", lambda candidate, lanes: {lane: "vm" for lane in lanes}):
            self.assertTrue(worker.whole_again(["third"]))

    def test_what_the_first_lanes_measured_and_their_choice_outlive_the_rest_of_the_gate(self):
        worker, seen = mq.Worker(mq.Queue(self.repo)), []
        worker.unrun, worker.rest_options = ["third"], {"members": {"third": ["x"]}}
        worker.measured, worker.gate_executions = {"seconds": 1}, {"first": {"testedRevision": "c"}}
        def gate(lanes, round_name, **options):
            seen.append((lanes, options))
            worker.measured, worker.gate_executions = None, {"third": {"testedRevision": "c"}}
            return 0, None
        with patch.object(worker, "gate", gate), patch.object(worker, "reset") as reset:
            self.assertEqual(worker.finish_gate("c", "round"), (0, None))
        reset.assert_called_once_with("c")
        self.assertEqual(seen, [(["third"], {"members": {"third": ["x"]}})])
        self.assertEqual((worker.measured, sorted(worker.gate_executions)), ({"seconds": 1}, ["first", "third"]))


class DeclaredFailures(unittest.TestCase):
    """The parts of a failedTests lane's reruns: the JUnit XML it names its failures in and the setting itself
    (vocaro/queuekeeper#109)."""

    def test_the_failed_and_erred_cases_of_a_junit_file_are_named_classname_dot_name(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "junit.xml"
            path.write_text("<testsuites><testsuite><testcase classname='a.B' name='one'><failure/></testcase>"
                            "<testcase classname='a.B' name='two'/><testcase name='three'><error/></testcase>"
                            "<testcase classname='a.B' name='one'><failure/></testcase></testsuite></testsuites>")
            self.assertEqual(mq.junit_failures(path), (["a.B.one", "three"], None))
            path.write_text("<testsuite><testcase classname='a.B' name='two'/></testsuite>")
            self.assertEqual(mq.junit_failures(path), (None, f"{path} names no failed test"))
            path.write_text("<testsuite>")
            self.assertTrue(mq.junit_failures(path)[1].startswith(f"{path} cannot be read: "))
            self.assertEqual(mq.junit_failures(Path(folder) / "none.xml"),
                             (None, "the lane wrote no none.xml in its results folder"))

    def test_a_group_reruns_its_one_failed_lane_that_declares_failed_tests(self):
        declared = {"results": "j.xml", "rerun": ["t", "{test}"]}
        lanes = {"one": {"command": ["x"], "failedTests": declared}, "two": {"command": ["y"]},
                 "group": {"parallel": ["one", "two"]}}
        self.assertEqual(mq.declared_failures(lanes, "one", []), ("one", declared))
        self.assertEqual(mq.declared_failures(lanes, "group", ["one"]), ("one", declared))
        self.assertIsNone(mq.declared_failures(lanes, "group", ["one", "two"]))
        self.assertIsNone(mq.declared_failures(lanes, "group", ["two"]))
        self.assertIsNone(mq.declared_failures(lanes, "two", []))

    def test_the_setting_is_checked_when_the_configuration_loads(self):
        good = {"results": "junit.xml", "rerun": ["scripts/test.sh", "--only", "{test}"], "paths": ["src/"]}
        for changed, message in (({}, None),
                                 ({"paths": "src/"}, "paths lists the files"),
                                 ({"results": "/abs.xml"}, "relative and inside it"),
                                 ({"results": "../out.xml"}, "relative and inside it"),
                                 ({"rerun": ["scripts/test.sh"]}, "names {test}"),
                                 ({"rerun": "scripts/test.sh {test}"}, "names {test}"),
                                 ({"other": 1}, "needs results and rerun")):
            settings = {key: value for key, value in {**good, **changed}.items() if value is not None}
            with self.subTest(changed), tempfile.TemporaryDirectory() as root:
                (Path(root) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                    "gate": {"command": ["true"], "failedTests": settings}}}))
                if message is None: configuration.load(root)
                else:
                    with self.assertRaisesRegex(ValueError, f"gate.failedTests.*{message}"): configuration.load(root)


if __name__ == "__main__":
    unittest.main()

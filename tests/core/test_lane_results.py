"""The lane-result vocabulary: the tests a log counts as run, skipped and unmeasured."""
from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import lane_results


class LaneResultTests(unittest.TestCase):
    def test_zero_tests_cannot_pass_but_a_swift_testing_run_is_not_its_zero_test_xctest_shim(self):
        for text in ["** TEST SUCCEEDED **", "Executed 0 tests, with 0 failures", "Ran 0 tests in 0.000s\nOK", "Test run with 0 tests in 0 suites passed"]:
            with self.assertRaises(ValueError): lane_results.require_tests(text)
        self.assertEqual(lane_results.require_tests("Executed 0 tests, with 0 failures\nTest run with 30 tests in 2 suites passed after 1s"), 30)

        self.assertEqual(lane_results.require_tests("Ran 43 tests in 0.5s\n\nOK",43),43)

    def test_a_run_counts_each_bundle_and_swift_testing_run_once(self):
        def xctest(top, bundles):
            """swift test and xcodebuild run each bundle under its own top suite (Xcode 27.1, October 2026)."""
            executed = "\t Executed {} tests, with 0 failures (0 unexpected) in 0.1 (0.1) seconds"
            return "".join(f"Test Suite '{top}' started at 2026-10-22 23:11:16.585.\n"
                           f"Test Suite '{name}.xctest' started at 2026-10-22 23:11:16.587.\n"
                           f"Test Suite '{name}Case' passed at 2026-10-22 23:11:16.700.\n{executed.format(count)}\n"
                           f"Test Suite '{name}.xctest' passed at 2026-10-22 23:11:16.744.\n{executed.format(count)}\n"
                           f"Test Suite '{top}' passed at 2026-10-22 23:11:16.744.\n{executed.format(count)}\n"
                           for name, count in bundles)
        swift_testing = "✔ Test run with 65 tests in 5 suites passed after 6.436 seconds.\n"
        whole = xctest("All tests", [("Writing", 42), ("Viewing", 2516), ("Reading", 732)]) + swift_testing + \
            "✔ Test run with 0 tests in 0 suites passed after 0.001 seconds.\n"
        self.assertEqual(lane_results.require_tests(whole, 3355, expected=3355), 3355)
        filtered = xctest("Selected tests", [("Writing", 0), ("Viewing", 0), ("Reading", 8)])
        self.assertEqual(lane_results.require_tests(filtered, expected=8), 8)
        # A wrapper's total for each simulator counts, but not beside the totals it sums.
        summaries = "Passed: iPhone (iOS 27.0): Executed 3252 tests\nPassed: iPad (iOS 27.0): Executed 3252 tests\n"
        self.assertEqual(lane_results.require_tests(summaries, expected=6504), 6504)
        device = xctest("All tests", [("Writing", 16), ("Viewing", 2439), ("Reading", 732)]) + swift_testing
        self.assertEqual(lane_results.require_tests(device + summaries.splitlines()[0], expected=3252), 3252)
        self.assertEqual(lane_results.require_tests("Ran 40 tests in 1.0s\n\nOK\nRan 3 tests in 0.1s\n\nOK\n", expected=43), 43)

    def test_skipped_tests_count_toward_no_minimum(self):
        # XCTest and unittest count their skips in their totals and name them apart (Xcode 27.1,
        # Python 3.14, October 2026).
        def xctest(top, executed, skipped):
            line = f"\t Executed {executed} tests, with {skipped} tests skipped and 0 failures (0 unexpected) in 0.3 (0.3) seconds"
            return (f"Test Suite '{top}' started at 2026-10-26 07:00:00.000.\nTest Suite 'P.xctest' passed at 2026-10-26 07:00:00.300.\n"
                    f"{line}\nTest Suite '{top}' passed at 2026-10-26 07:00:00.300.\n{line}\n")
        cases = [(xctest("All tests", 16, 9), 7, 9), (xctest("Selected tests", 6, 6), 0, 6),
                 ("\t Executed 4 tests, with 1 test skipped and 0 failures (0 unexpected) in 0.1 (0.1) seconds\n", 3, 1),
                 ("Ran 4 tests in 0.01s\n\nOK (skipped=4)\n", 0, 4),
                 ("Ran 5 tests in 0.01s\n\nFAILED (failures=1, skipped=2, expected failures=1)\n", 3, 2),
                 ("Ran 3 tests in 0.01s\n\nOK (expected failures=1)\n", 3, 0),
                 # A wrapper that counts skips apart already left them out of its N.
                 ("Passed: iPhone: Executed 7 tests, 9 skipped\n", 7, 9)]
        for text, executed, skipped in cases:
            with self.subTest(text):
                self.assertEqual((lane_results.executed_tests(text), lane_results.skipped_tests(text)), (executed, skipped))
        # A run whose every selected test skipped establishes no coverage, and says why.
        for text in [xctest("Selected tests", 6, 6), "Ran 4 tests in 0.01s\n\nOK (skipped=4)\n"]:
            with self.subTest(text), self.assertRaisesRegex(ValueError, r"observed 0 \(\d skipped, which do not count\)"):
                lane_results.require_tests(text)
        self.assertEqual(lane_results.require_tests(xctest("All tests", 16, 9), 7), 7)
        # Swift Testing's total counts what it skipped or canceled; each has its own line
        # (Swift 6.4, October 2026).
        swift_testing = ("◇ Test run started.\n➜ Test conditionallyOff() skipped.\n◇ Test cancels() started.\n"
                         '➜ Test disabled() skipped: "off"\n'
                         '➜ Test cancels() was cancelled after 0.001 seconds: "Unavailable here"\n'
                         "✔ Test runs() passed after 0.001 seconds.\n"
                         "✔ Test run with 4 tests in 1 suite passed after 0.001 seconds.\n")
        self.assertEqual((lane_results.executed_tests(swift_testing), lane_results.skipped_tests(swift_testing)), (1, 3))
        self.assertEqual(lane_results.executed_tests(xctest("All tests", 3, 2) + swift_testing), 2)
        with self.assertRaisesRegex(ValueError, "at least 16 executed tests; observed 7"):
            lane_results.require_tests(xctest("All tests", 16, 9), 16)

    def test_a_simulator_matrix_line_counts_the_skips_it_names_beside_its_count(self):
        # qk apple simulator-tests's line for a device leaves its skips out of N and names them after it
        # (ExampleApp's gate on the other Mac, 2026-11-18, vocaro/queuekeeper#250).
        cases = [("PASS iPhone-17-Pro: Executed 57 tests, 5 skipped in 106s; log: /x/iPhone-17-Pro.log\n", (62, 5)),
                 ("PASS iPhone-17-Pro: Executed 57 tests, 0 skipped in 106s\n", (57, 0)),
                 ("PASS iPhone-17-Pro: Executed 57 tests in 106s\n", (57, 0)),
                 ("FAIL iPad: Executed 5 tests, 1 skipped, 2 failed in 40s\n", (6, 1)),
                 ("FAIL iPad: Executed 0 tests, 3 skipped in 40s\n", (3, 3)),
                 ("FAIL iPhone: Executed 62 tests, 5 skipped, 1 failed in 3 shards; iPhone-2 failed with status 65\n", (67, 5)),
                 # Two devices' lines add up.
                 ("PASS iPhone: Executed 3 tests, 1 skipped in 9s\nPASS iPad: Executed 4 tests, 2 skipped in 9s\n", (10, 3)),
                 # Controls: numbers that follow the count but are not its skips.
                 ("FAIL iPad: Executed 5 tests, 2 failed in 40s\n", (5, 0)),
                 ("PASS iPad: Executed 5 tests in 3 shards, 2 skipped\n", (5, 0)),
                 ("PASS iPad: Executed 5 tests, 2 failed, 3 skipped in 40s\n", (5, 0)),
                 ("PASS iPad: Executed 5 tests, 3 skippedness\n", (5, 0)),
                 ("PASS iPad: Executed 5 tests, 12 shards skipped\n", (5, 0)),
                 # XCTest's wording counts its skips within N.
                 ("Executed 5 tests, with 2 tests skipped and 0 failures (0 unexpected) in 0.1 (0.1) seconds\n", (5, 2))]
        for text, found in cases:
            with self.subTest(text):
                self.assertEqual(lane_results.counted(text), found)
        line = cases[0][0]
        self.assertEqual((lane_results.executed_tests(line), lane_results.skipped_tests(line)), (57, 5))
        self.assertEqual(lane_results.require_tests(line, expected=57), 57)
        # A device whose every test skipped establishes nothing, and says why.
        with self.assertRaisesRegex(ValueError, r"observed 0 \(3 skipped, which do not count\)"):
            lane_results.require_tests(cases[4][0])
        # The shard's own line is no count, so the device's line alone counts.
        self.assertIsNone(lane_results.counted("SHARD iPad-1: status 0, ran 5 tests, 2 skipped in 9s; log: /x\n"))

    def test_an_expected_count_must_match_exactly(self):
        self.assertEqual(lane_results.require_tests("Executed 0 tests\nTest run with 3 tests in 1 suite passed", expected=3), 3)
        for text in ["Ran 2 tests", "Ran 4 tests", "** TEST SUCCEEDED **"]:
            with self.subTest(text), self.assertRaisesRegex(ValueError, "exactly 3"):
                lane_results.require_tests(text, expected=3)


    # Tests selected as `qk run --expect 2 LANE -- --filter ...` selects them, in Swift 6.4's lines.
    CANCELED = '-> Test %s() was cancelled after 0.001 seconds: "Set CORPUS for the admitted corpus."\n'

    TWO_CANCELED = CANCELED % "a" + CANCELED % "b" + "Test run with 2 tests in 1 suite passed after 0.001 seconds.\n"

    ONE_CANCELED = CANCELED % "a" + "Test run with 2 tests in 1 suite passed after 0.001 seconds.\n"

    def test_an_expected_count_short_only_by_skips_is_not_run_and_any_other_miss_is_a_plain_failure(self):
        for text in [self.TWO_CANCELED, self.ONE_CANCELED, "Ran 2 tests in 0.1s\n\nOK (skipped=1)\n"]:
            with self.subTest(text), self.assertRaises(lane_results.NotRun):
                lane_results.require_tests(text, expected=2)
        # Controls: two canceled of three expected, one over, one short with nothing skipped, and no count at all.
        for text, expected in [(self.TWO_CANCELED, 3), ("Ran 3 tests", 2), ("Ran 1 tests", 2), ("** TEST SUCCEEDED **", 2)]:
            with self.subTest(text), self.assertRaises(ValueError) as raised:
                lane_results.require_tests(text, expected=expected)
            self.assertNotIsInstance(raised.exception, lane_results.NotRun)

    def test_a_skip_or_cancellation_whose_reason_begins_unmeasured_reports_an_unmeasured_test(self):
        # swift test and xcodebuild print the first two alike, and exit 0; unittest prints its reason
        # only when verbose (Swift 6.4, Xcode 27.1, Python 3.14, October 2026).
        xctest = "/p/Tests/T.swift:6: -[ProbeTests.ProbeXCTests testUnmeasured] : Test skipped - Unmeasured: the 80 s backstop passed"
        swift_testing = '➜ Test swiftTestingUnmeasured() was cancelled after 0.001 seconds: "Unmeasured: the 80 s backstop passed"'
        python = "test_unmeasured (test_probe.Probe.test_unmeasured) ... skipped 'Unmeasured: the 80 s backstop passed'"
        measured = ["/p/Tests/T.swift:9: -[ProbeTests.ProbeXCTests testOther] : Test skipped - needs a Mac",
                    "Test Case '-[ProbeTests.ProbeXCTests testUnmeasured]' skipped (0.002 seconds).",
                    '➜ Test other() was cancelled after 0.001 seconds: "the window closed"',
                    "test_other (test_probe.Probe.test_other) ... skipped 'needs a Mac'",
                    "Unmeasured: macOS: 1 tests a busy host decided; see mac.log"]
        # A wrapper's summary that repeats a line adds no test.
        log = "\n".join([*measured, xctest, swift_testing, python, xctest]) + "\n"
        self.assertEqual(lane_results.unmeasured_tests(log), [xctest, swift_testing, python])
        self.assertEqual(lane_results.unmeasured_tests("\n".join(measured)), [])

    # Lines a real `swift test` printed for reasons of several lines (Swift 6.4.4, testing library 2503, 2026-12-24;
    # vocaro/queuekeeper#674): the test, then what it printed. The reason is raw, with nothing to mark its end.
    SEVERAL_LINES = {
        "skipsOnTwoLines()": '➜ Test skipsOnTwoLines() skipped: "planned\nsecond line"\n',
        "skipsWithQuotes()": '➜ Test skipsWithQuotes() skipped: "one "quoted" word\nand "another"\n\nafter an empty line"\n',
        "skipsWithAQuoteAtALinesEnd()": '➜ Test skipsWithAQuoteAtALinesEnd() skipped: "ends a line with a quote "here"\n'
                                        'and goes on"\n',
        '"a "shown" name" (aka \'named()\')': '➜ Test "a "shown" name" (aka \'named()\') skipped: "named\nsecond line"\n',
        "skipsWithTrailingBreak()": '➜ Test skipsWithTrailingBreak() skipped: "ends with a line break\n"\n',
        "cancelsOnTwoLines()": '➜ Test cancelsOnTwoLines() was cancelled after 0.001 seconds: "the window closed\n'
                               'second line"\n',
        "cancelsUnmeasured()": '➜ Test cancelsUnmeasured() was cancelled after 0.001 seconds: "Unmeasured: the host was busy\n'
                               'load 40\n"quoted" end"\n',
        "cancelsUnmeasuredLater()": '➜ Test cancelsUnmeasuredLater() was cancelled after 0.001 seconds: "the host was busy\n'
                                    'Unmeasured: load 40"\n'}

    def test_a_swift_testing_reason_of_several_lines_is_one_skip_and_hides_nothing_after_it(self):
        after = ("✔ Test passes() passed after 0.001 seconds.\n"
                 "✘ Test fails() failed after 0.001 seconds with 1 issue.\n"
                 '➜ Test skipsOnOneLine() skipped: "one line"\n'
                 "✘ Test run with 4 tests in 1 suite failed after 0.003 seconds with 1 issue.\n")
        for test, printed in self.SEVERAL_LINES.items():
            # Other tests' output can come between a reason's lines, and the log can end within one.
            opening, rest = printed.split("\n", 1)
            for log in (printed + after, f"{opening}\nother output 3\n{rest}{after}", f"{after}{opening}\n"):
                with self.subTest(log):
                    self.assertEqual(lane_results.counted(log), (4, 2))
                    self.assertEqual(len(lane_results.canceled_tests(log)), 2)
                    self.assertEqual({entry["test"] for entry in lane_results.skip_evidence(log, 2)["skips"]},
                                     {test, "skipsOnOneLine()"})
                    # Only a reason that begins with the word says that the host decided the test.
                    self.assertEqual(lane_results.unmeasured_tests(log),
                                     [opening] if test == "cancelsUnmeasured()" else [])

    def test_a_reasons_line_that_looks_like_a_result_never_hides_a_real_one(self):
        # From the same run. Nothing tells such a line from another test's, so each is read as it looks.
        log = ('➜ Test skipsWithResultLines() skipped: "looks like results\n✔ Test other() passed after 0.001 seconds.\n'
               '➜ Test ghost() skipped: "not real"\n'
               '➜ Test cancels() was cancelled after 0.001 seconds: "Unmeasured: together\nsecond line"\n'
               "✔ Test run with 5 tests in 1 suite passed after 0.003 seconds.\n")
        self.assertEqual(lane_results.counted(log), (5, 3))
        self.assertEqual(len(lane_results.unmeasured_tests(log)), 1)

    def test_a_reason_that_begins_unmeasured_is_read_however_it_goes_on(self):
        lines = ['➜ Test a() was cancelled after 0.001 seconds: "Unmeasured:',
                 '➜ Test a() skipped: "Unmeasured: skipped by a trait',
                 '➜ Test a() skipped: "Unmeasured: skipped by a trait"',
                 "/p/T.swift:6: -[M.C testA] : Test skipped - Unmeasured:",
                 # Python 3.14's repr of a reason with a line break, and of one with an apostrophe.
                 r"test_a (m.C.test_a) ... skipped 'Unmeasured:\nsecond'",
                 """test_a (m.C.test_a) ... skipped "Unmeasured: the host wasn't ready" """.strip()]
        for line in lines:
            with self.subTest(line):
                self.assertEqual(lane_results.unmeasured_tests(f"{line}\nsecond line\n"), [line])

    def test_reading_reasons_stays_fast_on_a_large_log(self):
        # Patterns that looked for a reason's end, or went back over a long line, would take minutes on these.
        cancels = "➜ Test " + "a was cancelled after " * 20_000 + "\n"
        unclosed = '➜ Test a() skipped: "opens\n' + 'a line of "output"\n' * 200_000
        began = time.process_time()
        lane_results.unmeasured_tests(cancels + unclosed)
        self.assertEqual(lane_results.counted(f"{unclosed}✔ Test run with 2 tests in 1 suite passed after 1 seconds.\n"), (2, 1))
        self.assertLess(time.process_time() - began, 10)

    def test_a_line_that_begins_unmeasured_is_the_projects_own_reason(self):
        # As example-project's gate said on 2026-11-12, had it begun its line so (vocaro/queuekeeper#30).
        voided = ("Unmeasured: RunGroupAwareFractureComponentUnionChecks voided its own measurement (gate exit 3) - 15 "
                  "row(s) pass, none fail, but a timing it depends on could not be trusted. Rerun on an idle machine.")
        others = ["NON-RUN: a line of another prefix", "queuekeeper: unmeasured: Owned command timed out after 2s",
                  "test_x (m.X) ... skipped 'Unmeasured: the voices were not ready'", "Unmeasured:", "Unmeasured:   ",
                  "unmeasured: lower case", "The check said Unmeasured: mid-line"]
        log = "\n".join([*others, voided, "\tUnmeasured: indented ", voided]) + "\n"
        self.assertEqual(lane_results.unmeasured_reasons(log), [voided, "Unmeasured: indented"])
        self.assertEqual(lane_results.unmeasured_reasons("\n".join(others)), [])
        # Such a line is no test, so it never makes a run that exits 0 unmeasured.
        self.assertEqual(lane_results.unmeasured_tests(log), ["test_x (m.X) ... skipped 'Unmeasured: the voices were not ready'"])

    def test_skip_evidence_keeps_named_runner_skips_apart_from_aggregate_counts(self):
        log = ("/p/Case.swift:6: -[Example.Cases testUnavailable] : Test skipped - needs a Mac\n"
               '➜ Test swiftUnavailable() skipped: "needs a fixture"\n'
               "test_other (mod.Cases.test_other) ... skipped 'not supported'\n"
               "SKIPPED tests/test_sample.py::test_one[2] - Skipped: needs model\n"
               "SKIPPED [2] tests/test_sample.py:15: folded summary\n")
        found = lane_results.skip_evidence(log, 6)
        self.assertEqual((found["reported"], found["coverage"], found["truncated"]), (6, "partial", False))
        self.assertEqual(found["skips"], [
            {"runner": "xctest", "test": "-[Example.Cases testUnavailable]", "reason": "needs a Mac"},
            {"runner": "swift-testing", "test": "swiftUnavailable()", "reason": "needs a fixture"},
            {"runner": "unittest", "test": "mod.Cases.test_other", "reason": "not supported"},
            {"runner": "pytest", "test": "tests/test_sample.py::test_one[2]", "reason": "needs model"},
        ])
        self.assertEqual(lane_results.skip_evidence("Ran 6 tests\n\nOK (skipped=2)", 2),
                         {"reported": 2, "coverage": "aggregate-only", "truncated": False, "skips": []})
        repeated = lane_results.skip_evidence(log + log, 4)
        self.assertEqual((repeated["coverage"], repeated["repeatedIdentities"]), ("partial", True))
        self.assertEqual(repeated["skips"], found["skips"])

    def test_skip_evidence_caps_both_entries_and_fields(self):
        reason = "a" * (lane_results.SKIP_EVIDENCE_FIELD + 1)
        count = lane_results.SKIP_EVIDENCE_ITEMS + 1
        log = "".join(f"test_a (module.Cases.test_{i}) ... skipped '{reason}'\n" for i in range(count))
        found = lane_results.skip_evidence(log, count)
        self.assertEqual((found["coverage"], found["truncated"]), ("partial", True))
        self.assertEqual(len(found["skips"]), count - 1)
        self.assertEqual(found["skips"][0]["reason"], reason[:-1])


    # pytest 8.4.2's output, with and without pytest-xdist 3.8.0 (Python 3.12, 2026-11-03), on a
    # module of passes, skips, unittest skips, xfails, a failure, a fixture error and a warning.
    PYTEST_SKIPS = ("=========================== short test summary info ============================\n"
                    "SKIPPED test_sample.py::test_skip - Skipped: needs a fixture\n"
                    "SKIPPED test_sample.py::test_unmeasured_a - Skipped: Unmeasured: model unavailable\n"
                    "SKIPPED test_sample.py::test_unmeasured_b - Skipped: Unmeasured: model unavailable\n"
                    "SKIPPED test_sample.py::test_same_reason[1] - Skipped: Unmeasured: same line\n"
                    "SKIPPED test_sample.py::test_same_reason[2] - Skipped: Unmeasured: same line\n"
                    "SKIPPED test_sample.py::Case::test_ut_unmeasured - Skipped: Unmeasured: device away\n")

    def test_a_pytest_run_counts_from_its_summary_line(self):
        cases = [("========================= 1 passed, 1 skipped in 0.00s =========================\n", 1, 1),
                 # -q drops the frame; a gate that indents its steps indents it.
                 ("1 failed, 5 passed, 9 skipped, 1 xfailed, 1 xpassed, 1 warning, 1 error in 0.16s\n", 8, 9),
                 ("      1 failed, 10468 passed, 24 skipped in 589.31s (0:09:49)\n", 10469, 24),
                 # Deselected tests, warnings and errors are not tests that ran.
                 ("= 1 failed, 4 passed, 7 skipped, 1 deselected, 1 xfailed, 1 xpassed, 1 warning, 1 error in 0.02s =\n", 7, 7),
                 ("=== 3 passed, 2 warnings, 2 errors in 1.50s ===\n", 3, 0),
                 ("============================ 18 deselected in 0.01s ============================\n", 0, 0),
                 ("============================ no tests ran in 0.01s =============================\n", 0, 0)]
        for text, executed, skipped in cases:
            with self.subTest(text):
                log = "collected 18 items\n\ntest_ok.py .s    [100%]\n\n" + self.PYTEST_SKIPS + text
                self.assertEqual((lane_results.executed_tests(log), lane_results.skipped_tests(log)), (executed, skipped))
        self.assertEqual(lane_results.require_tests("10 passed in 0.5s\n", 10, expected=10), 10)
        with self.assertRaisesRegex(ValueError, r"observed 0 \(4 skipped, which do not count\)"):
            lane_results.require_tests("==== 4 skipped in 0.01s ====\n")
        # Beside a unittest run in the same log, each counts once.
        self.assertEqual(lane_results.require_tests("Ran 40 tests in 1.0s\n\nOK (skipped=2)\n3 passed, 1 skipped in 0.1s\n",
                                                expected=41), 41)

    # cargo test --workspace's output (cargo 1.95.0, 2026-11-26) on two crates: alpha's unit tests, one of them
    # ignored, and its one documentation test; beta's unit tests, an integration test binary, and documentation tests
    # that run 0 tests.
    CARGO_WORKSPACE = (Path(__file__).with_name("fixtures") / "cargo-test-workspace.log").read_text()

    def test_a_cargo_test_run_counts_each_binarys_summary_line(self):
        log = self.CARGO_WORKSPACE
        self.assertIn("   Doc-tests beta\n\nrunning 0 tests\n", log)
        self.assertEqual(log.count("test result: "), 5)
        # 3 + 2 + 2 + 1 + 0 passed, and alpha's ignored test skipped.
        self.assertEqual(lane_results.counted(log), (9, 1))
        self.assertEqual((lane_results.executed_tests(log), lane_results.skipped_tests(log)), (8, 1))
        self.assertEqual(lane_results.require_tests(log, 8, expected=8), 8)
        result = "test result: {}. {} passed; {} failed; {} ignored; 0 measured; {} filtered out; finished in 0.01s\n"
        cases = [(result.format("FAILED", 1, 2, 0, 0), 3, 0),
                 # A name filter's unselected tests count for neither; -q prints the same line.
                 (result.format("ok", 2, 0, 1, 14), 2, 1),
                 # A cut-off run's binary with no finished-in time, indented by a wrapper that indents its steps.
                 ("    test result: ok. 4 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n", 4, 0)]
        for text, executed, skipped in cases:
            with self.subTest(text):
                self.assertEqual((lane_results.executed_tests(text), lane_results.skipped_tests(text)), (executed, skipped))
        # A run whose every binary ran nothing reports a count, of none.
        nothing = result.format("ok", 0, 0, 0, 0) * 3
        self.assertEqual(lane_results.counted(nothing), (0, 0))
        with self.assertRaisesRegex(ValueError, "observed 0"): lane_results.require_tests(nothing)
        with self.assertRaisesRegex(ValueError, r"observed 0 \(2 skipped, which do not count\)"):
            lane_results.require_tests(result.format("ok", 0, 0, 2, 0))
        # A test's own name or a line that merely mentions a result is no count.
        for text in ["test tests::result ... ok\n", "running 4 tests\n", "the test result: ok. 3 passed\n",
                     "test result: ok. 3 passed; 0 failed\n"]:
            with self.subTest(text):
                self.assertIsNone(lane_results.counted(text))

    def test_what_a_test_prints_within_a_qk_unittest_process_is_no_other_suites_count(self):
        # What test_device_pass's fake runner printed into Queuekeeper's own gate log, 15 times, each counted as a
        # test beside the 2563 the runner counted (vocaro/queuekeeper#153), and other runners' lines a test may print.
        ran = "\n" + "-" * 70 + "\nRan 2 tests in 0.670s\n\nOK\n"
        printed = ["Executed 1 test, with 0 failures", "Passed: iPhone (iOS 27.0): Executed 3252 tests",
                   "Test Suite 'All tests' passed at 2026-10-22 23:11:16.744.\n\t Executed 7 tests, with 0 failures",
                   "✔ Test run with 65 tests in 5 suites passed after 6.436 seconds.", "=== 3 passed, 1 skipped in 0.1s ==="]
        summary = "queuekeeper unittest: 4 tests (0 skipped) in 2 processes, 8 at a time, 1.2s: OK\n"
        for line in printed:
            with self.subTest(line):
                log = (f"== test_a.A[1]: OK (2 tests, 0.5s)\ntest_one (test_a.A.test_one) ... {line}\nok\n"
                       f"test_two (test_a.A.test_two) ... ok\n{ran}"
                       f"== test_a.A[2]: OK (2 tests, 0.6s)\ntest_three (test_a.A.test_three) ... ok\n{line}\n"
                       f"test_four (test_a.A.test_four) ... ok\n{ran}{summary}")
                self.assertEqual(lane_results.counted(log), (4, 0))
                self.assertEqual(lane_results.require_tests(log, expected=4), 4)
                # The same line outside the processes is a run of its own, before them or after their summary.
                beside = lane_results.counted(line + "\n")
                self.assertEqual(lane_results.counted(line + "\n" + log), (4 + beside[0], beside[1]))
                self.assertEqual(lane_results.counted(log + line + "\n"), (4 + beside[0], beside[1]))

    def test_a_qk_xctest_process_still_counts_its_bundles_beside_a_qk_unittest_run(self):
        # qk apple xctest's line over a process names its skips, and what is under it is XCTest's own.
        bundle = ("Test Suite 'All tests' passed at 2026-10-22 23:11:16.744.\n"
                  "\t Executed 7 tests, with 1 test skipped and 0 failures (0 unexpected) in 0.1 (0.1) seconds\n")
        xctest = f"== Reading: OK (7 tests, 1 skipped, 1.2s)\n{bundle}"
        self.assertEqual(lane_results.counted(xctest + xctest), (14, 2))
        unittest_run = ("== test_a.A[1]: OK (2 tests, 0.5s)\nExecuted 1 test, with 0 failures\nRan 2 tests in 0.670s\n\nOK\n"
                        "queuekeeper unittest: 2 tests (0 skipped) in 1 processes, 8 at a time, 1.2s: OK\n")
        self.assertEqual(lane_results.counted(unittest_run + xctest), (9, 1))
        self.assertEqual(lane_results.counted(xctest + unittest_run), (9, 1))
        # A qk unittest run cut off before its summary ends at the next process's line, whichever runner's.
        cut = "== test_a.A[1]: OK (2 tests, 0.5s)\nExecuted 1 test, with 0 failures\nRan 2 tests in 0.670s\n\nOK\n"
        self.assertEqual(lane_results.counted(cut + xctest), (9, 1))

    def test_a_line_that_is_not_pytests_summary_is_no_count(self):
        for text in ["", self.PYTEST_SKIPS, "collected 16 items / 1 deselected / 15 selected\n",
                     "test_sample.py::test_pass PASSED                                         [  6%]\n",
                     "Bundle: 3 passed, 1 failed, 0 skipped\n", "the 3 passed checks in 2s were green\n",
                     "all 3 passed in 0.1s\n", "3 passed, 2 flaky in 0.1s\n", "3 passed\n",
                     "Lane: 3 passed in 0.1s\n"]:
            with self.subTest(text):
                self.assertIsNone(lane_results.counted(text))

    def test_a_pytest_skip_whose_reason_begins_unmeasured_reports_its_test(self):
        unmeasured = [line for line in self.PYTEST_SKIPS.splitlines() if "Unmeasured:" in line]
        self.assertEqual(lane_results.unmeasured_tests(self.PYTEST_SKIPS + "1 passed, 6 skipped in 0.1s\n"), unmeasured)
        # Folded by -rs, -ra or -rA without --no-fold-skipped, a line names no test but still
        # leaves the run unmeasured, an indented one too.
        folded = ["SKIPPED [1] test_sample.py:9: needs a fixture",
                  "SKIPPED [2] test_sample.py:43: Unmeasured: same line",
                  "      SKIPPED [1] tests/test_y.py: Unmeasured: the module's mark"]
        self.assertEqual(lane_results.unmeasured_tests("\n".join(folded)), [line.strip() for line in folded[1:]])
        measured = ["SKIPPED test_sample.py::test_skip - Skipped: needs a fixture",
                    "SKIPPED [1] test_sample.py:9: needs a fixture",
                    "SKIPPED test_sample.py::test_skip - Skipped: not Unmeasured: here",
                    # -v truncates a reason and xdist's -v drops it: neither names an unmeasured test.
                    "test_sample.py::test_unmeasured_a SKIPPED (Unmeasured: model unavail...) [ 25%]",
                    "[gw1] [ 25%] SKIPPED test_sample.py::test_unmeasured_a ",
                    "XFAIL test_sample.py::test_xfail - Unmeasured: reason",
                    "1 passed, 6 skipped in 0.1s"]
        self.assertEqual(lane_results.unmeasured_tests("\n".join(measured)), [])


class PrintedByTests(unittest.TestCase):
    """What qk unittest marks as printed by its tests (vocaro/queuekeeper#645)."""

    LEAK = "test_a (m.T.test_a) ... skipped 'Unmeasured: no model'"
    OTHER = "x.py:1: -[M.T test] : Test skipped - Unmeasured: real"

    def test_a_marked_stretch_is_read_only_from_what_it_states(self):
        stated = {"ran": 3, "skipped": 1, "unmeasured": [["test_b (m.T.test_b)", "Unmeasured:  a\nlock"]]}
        log = "\n".join(["Ran 2 tests in 1s", *lane_results.marked([self.LEAK, "Ran 9 tests in 1s"], stated),
                         self.OTHER]) + "\n"
        self.assertEqual(lane_results.counted(log), (5, 1))
        self.assertEqual(lane_results.unmeasured_tests(log),
                         ["test_b (m.T.test_b) ... skipped 'Unmeasured: a lock'", self.OTHER])
        # A test of qk unittest's own prints a marked stretch inside one.
        within = "\n".join(lane_results.marked(lane_results.marked([self.LEAK], stated), {"ran": 1, "skipped": 0}))
        self.assertEqual((lane_results.counted(within), lane_results.unmeasured_tests(within)), ((1, 0), []))

    def test_a_log_without_both_lines_is_read_whole(self):
        begin, body, end = lane_results.marked([self.LEAK], {"ran": 1, "skipped": 0})
        other = lane_results.marked([], {})[1]
        # An older runner's log, one cut off before the second line or within it, and one with another pair's.
        for lines in ([body], [begin, body], [begin, body, end[:-4]], [body, end], [begin, body, other]):
            with self.subTest(lines=lines):
                self.assertEqual(lane_results.unmeasured_tests("\n".join(lines)), [self.LEAK])


if __name__ == "__main__":
    unittest.main()

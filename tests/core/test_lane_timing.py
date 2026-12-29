import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import host_isolation
from host_isolation import stretched
from queuekeeper import agent_results, budgets, cli, config, lane_timing, lane_wait, merge_queue, offload_host, processes, remote
from test_support import farm as farm_fixture


def history(tmp):
    """A history of this test's own, beside an admission log of its own."""
    return patch.dict(os.environ, {"HEAVY_SLOT_DIR": tmp, lane_timing.STALE_VARIABLE: ""})


class Clock:
    def __init__(self): self.now = 0.0
    def __call__(self): return self.now


class BaselineTests(unittest.TestCase):
    def test_the_baseline_is_the_p90_of_recent_passing_runs_since_the_last_stale_mark(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            self.assertIsNone(lane_timing.baseline("P", "gate"))
            for index, seconds in enumerate([60, 62, 58, 61]): lane_timing.record("P", "gate", seconds, at=100 + index)
            self.assertIsNone(lane_timing.baseline("P", "gate"), "fewer than FEWEST runs make no baseline")
            lane_timing.record("P", "gate", 70, at=110)
            lane_timing.record("Other", "gate", 999, at=111)
            lane_timing.record("P", "lint", 999, at=112)
            found = lane_timing.baseline("P", "gate")
            self.assertEqual((found["p90"], found["median"], found["samples"]), (70, 61, 5))
            for index in range(lane_timing.RECENT): lane_timing.record("P", "gate", 10, at=200 + index)
            self.assertEqual(lane_timing.baseline("P", "gate")["p90"], 10, "only the newest RECENT runs count")
            lane_timing.mark_stale("P", ["gate"], "split the suite", at=300)
            self.assertIsNone(lane_timing.baseline("P", "gate"))
            for index in range(lane_timing.FEWEST): lane_timing.record("P", "gate", 30, at=301 + index)
            self.assertEqual(lane_timing.baseline("P", "gate")["p90"], 30)
            lane_timing.mark_stale("P", [lane_timing.EVERY_LANE], "new Mac", at=400)
            self.assertIsNone(lane_timing.baseline("P", "gate"))
            self.assertEqual(lane_timing.stale_marks("P"), {"gate": 300, "*": 400})

    def test_the_slowest_step_is_the_longest_wait_of_recent_passing_runs_on_that_host(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            for index, seconds in enumerate([120, 300, 90, 200]):
                self.assertTrue(lane_timing.record_step("P", "gate", "mini", seconds, at=100 + index))
            self.assertIsNone(lane_timing.slowest_step("P", "gate", "mini"), "fewer than FEWEST runs measure nothing")
            self.assertFalse(lane_timing.record_step("P", "gate", "mini", -1))
            self.assertFalse(lane_timing.record_step("P", "gate", "", 60))
            lane_timing.record_step("P", "gate", "mini", 150, at=110)
            lane_timing.record_step("P", "gate", "studio", 999, at=111)
            lane_timing.record_step("Other", "gate", "mini", 999, at=112)
            lane_timing.record("P", "gate", 999, at=113)
            self.assertEqual(lane_timing.slowest_step("P", "gate", "mini"), {"seconds": 300, "samples": 5})
            self.assertIsNone(lane_timing.baseline("P", "gate"), "a step is no run")
            for index in range(lane_timing.RECENT): lane_timing.record_step("P", "gate", "mini", 60, at=200 + index)
            self.assertEqual(lane_timing.slowest_step("P", "gate", "mini")["seconds"], 60)
            lane_timing.mark_stale("P", ["gate"], "split the suite", at=300)
            self.assertIsNone(lane_timing.slowest_step("P", "gate", "mini"))

    def test_marks_a_dispatch_carried_count_as_this_macs_own(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            for index in range(5): lane_timing.record("P", "gate", 30, at=100 + index)
            with patch.dict(os.environ, {lane_timing.STALE_VARIABLE: json.dumps({"gate": 200, "x": "bad"})}):
                self.assertEqual(lane_timing.carried(), {"gate": 200})
                self.assertIsNone(lane_timing.baseline("P", "gate"))
            self.assertIsNotNone(lane_timing.baseline("P", "gate"))

    def test_thresholds_are_relative_and_apply_only_after_min_samples(self):
        self.assertEqual(lane_timing.threshold("+25%"), ("percent", 25.0))
        self.assertEqual(lane_timing.threshold("+2m"), ("seconds", 120.0))
        self.assertEqual(lane_timing.threshold("+1.5h"), ("seconds", 5400.0))
        for bad in ("25%", "+0%", "+2d", "-5m", 5, None):
            with self.subTest(bad=bad), self.assertRaises(ValueError): lane_timing.threshold(bad)
        found = {"p90": 100, "median": 90, "samples": 10}
        self.assertEqual(lane_timing.fail_seconds({"fail": "+25%"}, found), 125)
        self.assertEqual(lane_timing.fail_seconds({"fail": "+2m"}, found), 220)
        self.assertIsNone(lane_timing.fail_seconds({"fail": "+2m", "minSamples": 11}, found))
        self.assertIsNone(lane_timing.fail_seconds({"fail": "+2m"}, {**found, "samples": 9}))
        self.assertIsNone(lane_timing.fail_seconds({}, found))
        self.assertIsNone(lane_timing.fail_seconds({"fail": "+2m"}, None))


class EstimateWordsTests(unittest.TestCase):
    """An estimate is said to the nearest minute, a tie down; a measurement keeps its seconds (#483)."""

    def test_an_estimate_rounds_to_the_nearest_minute_and_a_tie_rounds_down(self):
        said = [lane_timing.estimate_words(seconds) for seconds in (0, 29, 30, 31, 89, 90, 91, 630, 631, 3599, 3900, 3600, 7200)]
        self.assertEqual(said, ["<1m", "<1m", "<1m", "1m", "1m", "1m", "2m", "10m", "11m", "1h", "1h 5m", "1h", "2h"])

    def test_a_range_whose_ends_round_alike_is_one_value(self):
        self.assertEqual(lane_timing.range_words(700, 725), "12m")
        self.assertEqual(lane_timing.range_words(630, 725), "10m–12m")
        self.assertEqual(lane_timing.range_words(5, 20), "<1m")
        self.assertEqual(lane_timing.range_words(45, 4000, " to "), "1m to 1h 7m")

    def test_over_is_said_only_once_it_rounds_to_a_minute(self):
        self.assertEqual([lane_timing.over_words(seconds) for seconds in (1, 30, 31, 125)], ["", "", "1m over", "2m over"])

    def test_the_warning_says_the_usual_range_and_how_far_over_to_the_minute(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            for index, seconds in enumerate((700, 700, 700, 700, 725)): lane_timing.record("P", "gate", seconds, at=index)
            clock = Clock()
            pace = lane_timing.Pace("gate", {}, "P", live=Path(tmp) / "gate.json.timing", clock=clock)
            clock.now = 725 + 125
            said, _ = pace.observe()
            self.assertIn("(usually 12m, 2m over)", said)


class SettingTests(unittest.TestCase):
    def parsed(self, **lane):
        return config.parse(json.dumps({"schemaVersion": 1, "name": "test", "lanes": {
            "test": {"command": ["true"], **lane}}}))["lanes"]["test"]

    def test_timing_notice_and_a_stalls_notice_are_checked(self):
        self.parsed(timing={"warn": False, "fail": "+25%", "minSamples": 5}, notice="ask the owner first")
        self.parsed(stall={"seconds": 5, "notice": "a quiet build is a hang"})
        self.assertEqual(self.parsed(testAllowance=600)["testAllowance"], 600)
        for lane in ({"timing": {"fail": "25%"}}, {"timing": {"warn": 1}}, {"timing": {"minSamples": 4}},
                     {"timing": {"other": 1}}, {"timing": "+25%"}, {"notice": " "}, {"notice": 5},
                     {"stall": {"seconds": 5, "notice": ""}}, {"testAllowance": 0}, {"testAllowance": "600"}):
            with self.subTest(lane=lane), self.assertRaises(ValueError): self.parsed(**lane)

    def test_the_schema_lists_the_new_keys(self):
        schema = json.loads((Path(cli.TOOLKIT_ROOT) / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        text = json.dumps(schema)
        for key in ('"timing"', '"notice"', '"minSamples"', '"testAllowance"'): self.assertIn(key, text)

    def test_the_notice_is_the_stalls_then_the_lanes_then_the_default(self):
        self.assertEqual(lane_timing.notice({}), lane_timing.DEFAULT_NOTICE)
        self.assertIn("do not raise the limit just to make the gate pass", lane_timing.DEFAULT_NOTICE)
        lane = {"notice": "lane's", "stall": {"seconds": 1, "notice": "stall's"}}
        self.assertEqual(lane_timing.notice(lane), "lane's")
        self.assertEqual(lane_timing.notice(lane, stall=True), "stall's")
        self.assertEqual(lane_timing.notice({"notice": "lane's", "stall": {"seconds": 1}}, stall=True), "lane's")


class PaceTests(unittest.TestCase):
    def test_it_warns_once_past_the_p90_and_fails_past_the_threshold(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            for index in range(10): lane_timing.record("P", "gate", 100, at=index)
            clock, live = Clock(), Path(tmp) / "gate.json.timing"
            pace = lane_timing.Pace("gate", {"timing": {"fail": "+50%"}}, "P", live=live, clock=clock)
            self.assertTrue(pace.active())
            clock.now = 99
            self.assertEqual(pace.observe(), (None, None))
            found = lane_timing.live(Path(tmp) / "gate.json")
            self.assertEqual((found["state"], found["usualLowSeconds"], found["usualHighSeconds"], found["samples"]),
                             ("baseline", 100, 100, 10))
            self.assertNotIn("words", found, "the baseline is not a warning, including to an older reader")
            clock.now = 101
            said, failed = pace.observe()
            self.assertTrue(said.startswith(lane_timing.PREFIX + "warning: gate is taking longer than usual (usually 2m)"))
            self.assertIsNone(failed)
            self.assertEqual(lane_timing.live(Path(tmp) / "gate.json")["state"], "slow")
            clock.now = 120
            self.assertEqual(pace.observe(), (None, None), "the warning is said once")
            clock.now = 151
            said, failed = pace.observe()
            self.assertIn("failed: ", said)
            self.assertIn("+50%", failed)
            self.assertEqual(lane_timing.live(Path(tmp) / "gate.json")["state"], "failed")
            self.assertEqual(pace.summary()["failSeconds"], 150)

    def test_a_first_look_past_the_threshold_says_the_warning_with_the_failure(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            for index in range(10): lane_timing.record("P", "gate", 100, at=index)
            clock = Clock()
            pace = lane_timing.Pace("gate", {"timing": {"fail": "+50%"}}, "P", live=None, clock=clock)
            clock.now = 151
            said, failed = pace.observe()
            self.assertEqual([line.split(": ")[1] for line in said.splitlines()], ["warning", "failed"])
            self.assertEqual(lane_timing.found_in(said)[0], lane_timing.PREFIX + "warning: " + pace.warned)
            self.assertIn("+50%", failed)

    def test_without_a_baseline_or_with_warnings_off_there_is_nothing_to_watch(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            self.assertFalse(lane_timing.Pace("gate", {}, "P", live=None).active())
            for index in range(10): lane_timing.record("P", "gate", 100, at=index)
            self.assertFalse(lane_timing.Pace("gate", {"timing": {"warn": False}}, "P", live=None).active())
            self.assertTrue(lane_timing.Pace("gate", {"timing": {"warn": False, "fail": "+1m"}}, "P", live=None).active())

    def test_supervise_stops_a_run_past_its_threshold_as_too_slow(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            for index in range(10): lane_timing.record("P", "slow", 0.1, at=index)
            pace = lane_timing.Pace("slow", {"timing": {"fail": "+1s"}}, "P", live=None)
            log = Path(tmp) / "run.log"
            with contextlib.redirect_stderr(StringIO()) as error, self.assertRaises(processes.TooSlow):
                processes.run([sys.executable, "-c", "import time; time.sleep(60)"], cwd=tmp, log_path=log,
                              timeout=stretched(30), pace=pace)
            self.assertIn(lane_timing.PREFIX + "warning: slow is taking longer than usual", log.read_text())
            self.assertIn(lane_timing.PREFIX + "failed: slow ran past", log.read_text())
            self.assertIn(lane_timing.PREFIX + "warning:", error.getvalue())

    def test_a_sample_stalled_past_the_timeout_still_stops_the_run_as_too_slow(self):
        # vocaro/queuekeeper#283: under a load of about 100, a run past its 1.1 s threshold reached its 30 s timeout
        # instead. A ps that a loaded host stalls past both bounds, as here, once judged the run by its timeout first.
        # The 2 s timeout and the 3 s stall are the behavior under test, and stay fixed.
        real, calls = processes.snapshot, []
        def stalled():
            calls.append(None)
            if len(calls) == 2: time.sleep(3)
            return real()
        with tempfile.TemporaryDirectory() as tmp, history(tmp), patch.object(processes, "snapshot", stalled):
            for index in range(10): lane_timing.record("P", "slow", 0.1, at=index)
            pace = lane_timing.Pace("slow", {"timing": {"fail": "+1s"}}, "P", live=None)
            with contextlib.redirect_stderr(StringIO()), self.assertRaises(processes.TooSlow):
                processes.run([sys.executable, "-c", "import time; time.sleep(60)"], cwd=tmp,
                              log_path=Path(tmp) / "run.log", timeout=2, pace=pace)


class LaneRunTests(unittest.TestCase):
    def project(self, directory, lanes):
        (Path(directory) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "timed",
                                                                       "lanes": lanes}))

    def run_lane(self, directory, lane):
        with patch.object(cli, "source_identity", return_value={"revision": "abc"}), \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()) as error:
            status = cli.main(["--project", directory, "run", "--here", lane])
        return status, error.getvalue()

    def test_a_passing_run_joins_the_history_and_a_slow_one_fails_with_its_notice(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            self.project(directory, {
                "quick": {"command": [sys.executable, "-c", "print('Ran 1 test')"]},
                "slow": {"command": [sys.executable, "-c", "import time; time.sleep(60)"],
                         "timeout": round(stretched(60)), "timing": {"fail": "+1s", "minSamples": 5},
                         "notice": "split the lane instead"}})
            for _ in range(lane_timing.FEWEST):
                status, said = self.run_lane(directory, "quick")
                self.assertEqual(status, 0, said)
            found = lane_timing.baseline("timed", "quick")
            self.assertEqual(found["samples"], lane_timing.FEWEST)
            for index in range(lane_timing.FEWEST): lane_timing.record("timed", "slow", 0.1, at=index)
            status, said = self.run_lane(directory, "slow")
            self.assertEqual(status, 1, said)
            self.assertIn(lane_timing.PREFIX + "warning: slow is taking longer than usual", said)
            self.assertIn(lane_timing.NOTICE_PREFIX + "slow reached its timing fail threshold: split the lane instead",
                          said)
            receipt = json.loads((Path(directory) / ".build/queuekeeper/slow/source.json").read_text())
            self.assertEqual(receipt["outcome"], "failed")
            self.assertEqual(receipt["timing"]["samples"], lane_timing.FEWEST)
            log = (Path(directory) / ".build/queuekeeper/slow/run.log").read_text()
            self.assertEqual(lane_timing.found_in(log)[-1],
                             lane_timing.NOTICE_PREFIX + "slow reached its timing fail threshold: split the lane instead")
            self.assertEqual(lane_timing.baseline("timed", "slow")["samples"], lane_timing.FEWEST,
                             "a failed run joins no history")

    def test_a_timeout_shows_the_default_notice(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            self.project(directory, {"hang": {"command": [sys.executable, "-c", "import time; time.sleep(60)"],
                                              "timeout": 1}})
            status, said = self.run_lane(directory, "hang")
            self.assertNotEqual(status, 0, said)
            self.assertIn(lane_timing.NOTICE_PREFIX + "hang reached its timeout: do not raise the limit", said)

    def test_a_groups_members_are_each_timed_against_their_own_baselines(self):
        # vocaro/queuekeeper#284: a group's members ran with no warning, threshold or history.
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            wait = Path(tmp) / "both.json"
            self.project(directory, {
                "quick": {"command": [sys.executable, "-c", "print('Ran 1 test')"]},
                "slow": {"command": [sys.executable, "-c", "import time; time.sleep(60)"],
                         "timeout": round(stretched(60)), "timing": {"fail": "+1s", "minSamples": 5},
                         "notice": "split the lane instead"},
                "both": {"parallel": ["quick", "slow"]}})
            for index in range(lane_timing.FEWEST): lane_timing.record("timed", "slow", 0.1, at=index)
            with patch.object(cli, "source_identity", return_value={"revision": "abc"}), \
                    patch.dict(os.environ, {"QUEUEKEEPER_LANE_WAIT": str(wait)}), \
                    contextlib.redirect_stdout(StringIO()) as out, contextlib.redirect_stderr(StringIO()) as error:
                status = cli.main(["--project", directory, "run", "--here", "both"])
            said = out.getvalue() + error.getvalue()
            self.assertEqual(status, 1, said)
            self.assertIn(lane_timing.PREFIX + "warning: slow is taking longer than usual", said)
            notice = lane_timing.NOTICE_PREFIX + "slow reached its timing fail threshold: split the lane instead"
            self.assertIn(notice, said, "a member's limit shows the member's own notice")
            lanes = Path(directory) / ".build/queuekeeper/both/lanes"
            self.assertEqual(lane_timing.found_in((lanes / "slow.log").read_text())[-1], notice)
            member = json.loads((lanes / "slow.json").read_text())
            self.assertEqual((member["status"], member["timing"]["samples"]), (1, lane_timing.FEWEST))
            runs = [entry for entry in lane_timing.read() if entry.get("event") == "run" and entry["lane"] == "quick"]
            self.assertEqual([(entry["project"], entry["commit"]) for entry in runs], [("timed", "abc")],
                             "a passing member joins its own history")
            self.assertEqual(lane_timing.baseline("timed", "slow")["samples"], lane_timing.FEWEST)
            live = lane_timing.live(wait)
            self.assertEqual((live["lane"], live["state"], set(live["lanes"])), ("both", "failed", {"slow"}))

    def test_a_groups_live_record_holds_each_members_own(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            for name in ("a", "b"):
                for index in range(10): lane_timing.record("P", name, 100, at=index)
            live, clocks = Path(tmp) / "group.json.timing", {"a": Clock(), "b": Clock()}
            live.write_text(json.dumps({"words": "an earlier run's", "written": 0}))
            lane_timing.clear_live(live)
            paces = {name: lane_timing.Pace(name, {"timing": {"fail": "+50%"}}, "P", live=live, clock=clocks[name],
                                            group="group") for name in ("a", "b")}
            found = lane_timing.live(Path(tmp) / "group.json")
            self.assertEqual((found["state"], set(found["lanes"])), ("baseline", {"a", "b"}))
            self.assertNotIn("usualLowSeconds", found, "the group has no baseline of its own")
            self.assertNotIn("words", found)
            clocks["a"].now = 101
            paces["a"].observe()
            clocks["b"].now = 151
            paces["b"].observe()
            found = lane_timing.live(Path(tmp) / "group.json")
            self.assertEqual((found["lane"], found["state"]), ("group", "failed"))
            self.assertEqual(set(found["lanes"]), {"a", "b"})
            self.assertTrue(found["words"].startswith("b ran past"), "a failure's words come first")
            self.assertIn("a is taking longer than usual", found["words"])


class TimeoutWarningTests(unittest.TestCase):
    project, run_lane = LaneRunTests.project, LaneRunTests.run_lane
    doctor_warning = ("script-tests timeout is 117s, less than twice its longest recent passing run of "
                      "100.4s on build-mac (20 passing runs)")
    run_warning = "  warning: script-tests passed in 100.4s, using more than half of its 117s timeout"

    def test_doctor_uses_the_longest_pass_on_the_slower_mac(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            lane = "script-tests"
            self.project(directory, {lane: {"command": ["true"], "timeout": 117}})
            for at in range(5): lane_timing.record("timed", lane, 50, at=at + 1)
            lane_timing.mark_stale("timed", [lane], "new case mix", at=20)
            for at in range(5): lane_timing.record("timed", lane, 53, at=at + 21)
            other = Path(directory) / "remote-history"
            other.mkdir()
            with history(str(other)):
                lane_timing.record("timed", lane, 110, at=19)
                lane_timing.record("timed", lane, 108, at=21)
                # The last 19 ordinary passes and a slower complete pass, which p90 would miss.
                for at in range(19): lane_timing.record("timed", lane, 57, at=at + 22)
                (other / lane_timing.HISTORY).rename(other / lane_timing.PREVIOUS)
                lane_timing.record("timed", lane, 100.4, at=41)
                lane_timing.record("another-project", lane, 110, at=42)
            def ask(host, request):
                self.assertEqual(host, "second")
                with patch.object(offload_host, "admission_directory", return_value=other):
                    answer = offload_host.answer(request)
                self.assertTrue(all(row["project"] == "timed" for row in answer["timingHistory"]))
                return answer
            with farm_fixture.only(farm_fixture.mac("second", "build-mac")), \
                    patch.object(remote, "connection", return_value={}), \
                    patch.object(remote, "slow_connection", return_value=None), \
                    patch.object(remote, "reachable"), patch.object(remote, "ask", side_effect=ask), \
                    patch.object(remote, "leftover_census", return_value=({"leftovers": []}, None)), \
                    patch.object(remote, "compare_device_records"), patch.object(remote, "unplaceable_lanes", return_value=[]), \
                    patch.object(offload_host, "toolchain", side_effect=lambda _: {"hostHealth": {"largest": []}}), \
                    patch.object(cli, "fix_hosts", side_effect=lambda _, report: {**report, "remote": {}}) as fixed, \
                    contextlib.redirect_stdout(StringIO()) as out:
                status = cli.main(["--project", directory, "doctor"])
            doctor = json.loads(out.getvalue())
            self.assertEqual(status, 0, doctor)
            self.assertEqual([line for line in doctor["warnings"] if line.startswith("script-tests timeout")],
                             [self.doctor_warning])
            self.assertNotIn("timingHistory", fixed.call_args.args[1]["remote"])

    def test_doctor_needs_five_passing_runs_per_mac(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), patch.object(offload_host, "mac_name", return_value="desk"):
            lane_timing.mark_stale("P", ["lint"], "new workload", at=100)
            for at in range(4): lane_timing.record("P", "lint", 79, at=at + 101)
            with tempfile.TemporaryDirectory() as there, history(there):
                lane_timing.record("P", "lint", 75, at=99)
                for at in range(4): lane_timing.record("P", "lint", 95, at=at + 101)
                entries = lane_timing.read()
            self.assertEqual(lane_timing.timeout_warnings("P", {"lint": 100}, [("mini", entries)]), [])
            lane_timing.record("P", "lint", 79, at=105)
            self.assertEqual(lane_timing.timeout_warnings("P", {"lint": 100}, [("mini", entries)]),
                             ["lint timeout is 100s, less than twice its longest recent passing run of "
                              "79s on desk (5 passing runs)"])
            self.assertEqual(lane_timing.timeout_warnings("P", {"lint": 158}, []), [])

    def test_doctor_warns_when_a_timeout_is_over_three_times_the_slowest_run(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), patch.object(offload_host, "mac_name", return_value="desk"):
            for at in range(4): lane_timing.record("P", "lint", 100, at=at + 1)
            self.assertEqual(lane_timing.timeout_warnings("P", {"lint": 1000}, []), [])
            lane_timing.record("P", "lint", 100, at=5)
            self.assertEqual(lane_timing.timeout_warnings("P", {"lint": 300}, []), [])
            self.assertEqual(lane_timing.timeout_warnings("P", {"lint": 301}, []),
                             ["lint timeout is 301s, more than three times its longest recent passing run of "
                              "100s on desk (5 passing runs); the guide's sizing rule gives 240s"])
            lane_timing.mark_stale("P", ["lint"], "new workload", at=6)
            self.assertEqual(lane_timing.timeout_warnings("P", {"lint": 1000}, []), [])

    def test_doctor_never_calls_a_timeout_too_long_that_the_sizing_rule_gives(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), patch.object(offload_host, "mac_name", return_value="desk"):
            for at in range(5): lane_timing.record("P", "quick", 2.3, at=at + 1)
            self.assertEqual(lane_timing.timeout_warnings("P", {"quick": 60}, []), [])
            self.assertEqual(lane_timing.timeout_warnings("P", {"quick": 61}, []),
                             ["quick timeout is 61s, more than three times its longest recent passing run of "
                              "2.3s on desk (5 passing runs); the guide's sizing rule gives 60s"])
            for at in range(5): lane_timing.record("P", "round", 70, at=at + 1)
            # Twice 70 s rounds up to 180 s, which is under three times (210 s): the three-times bound decides.
            self.assertEqual(lane_timing.timeout_warnings("P", {"round": 180}, []), [])
            self.assertEqual(lane_timing.timeout_warnings("P", {"round": 210}, []), [])
            self.assertEqual(len(lane_timing.timeout_warnings("P", {"round": 211}, [])), 1)
        for seconds in (1, 19, 19.9, 20, 20.1, 61, 91, 299, 301, 1575):
            ceiling = max(3 * seconds, lane_timing.sized_timeout(seconds))
            self.assertFalse(lane_timing.too_far(seconds, lane_timing.sized_timeout(seconds)), seconds)
            self.assertFalse(lane_timing.too_far(seconds, ceiling), seconds)
            self.assertTrue(lane_timing.too_far(seconds, ceiling + 1), seconds)

    def test_the_sizing_rule_rounds_up_to_the_minute_then_to_five_minutes(self):
        self.assertEqual([lane_timing.sized_timeout(seconds) for seconds in (10, 100, 299, 300, 301, 1575)],
                         [60, 240, 600, 600, 900, 3300])

    def test_a_diagnostic_pass_keeps_its_reason_and_gives_no_timeout_warning(self):
        reason = "deliberately paused the worker"
        with patch.dict(os.environ, {lane_timing.TIMEOUT_EXCLUDE_VARIABLE: f"  {reason}  "}):
            status, said, receipt = self.timed_run(128.8, 201)
        self.assertEqual(status, 0, said)
        self.assertEqual(receipt["outcome"], "passed")
        self.assertEqual(receipt["timeoutCalibrationExcluded"], reason)
        self.assertNotIn("timeoutWarning", receipt)
        self.assertNotIn("using more than half", said)

    def test_doctor_uses_only_eligible_runs_but_normal_load_still_counts(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            project, lane = "timed", "script-tests"
            for at in range(4): lane_timing.record(project, lane, 53, at=at + 1)
            with patch.dict(os.environ, {lane_timing.TIMEOUT_EXCLUDE_VARIABLE: "paused truth-review worker"}):
                lane_timing.record(project, lane, 128.8, at=5)
            self.assertEqual(lane_timing.timeout_warnings(project, {lane: 201}, []), [])
            lane_timing.append({"event": "run", "project": project, "lane": lane, "seconds": 100.4,
                                "time": 6, "cpuBusy": 100})
            with patch.object(offload_host, "mac_name", return_value="build-mac"):
                self.assertEqual(lane_timing.timeout_warnings(project, {lane: 200}, []),
                                 ["script-tests timeout is 200s, less than twice its longest recent passing run of "
                                  "100.4s on build-mac (5 passing runs)"])
            self.assertEqual(lane_timing.timeout_warnings(project, {lane: 201}, []), [])
            self.assertEqual(lane_timing.baseline(project, lane)["samples"], 6)
            self.assertEqual(lane_timing.read()[4]["timeoutCalibrationExcluded"], "paused truth-review worker")

    def test_an_earlier_pass_is_excluded_by_its_exact_time_on_its_own_mac(self):
        project = "timed"
        # The report's sample times and durations, copied into a fixture rather than modifying the live journal.
        diagnostic = {"android-tests": (1796101823.635, 330.9, 99.0, 326),
                      "script-tests": (1796107519.87, 128.8, 100.4, 201)}
        timeouts = {lane: configured for lane, (_, _, _, configured) in diagnostic.items()}
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            self.project(directory, {lane: {"command": ["true"], "timeout": timeout}
                                     for lane, timeout in timeouts.items()})
            def timing(*arguments):
                return cli.main(["--project", directory, "timing", *arguments])
            for lane, (at, delayed, ordinary, _) in diagnostic.items():
                for index in range(5): lane_timing.record(project, lane, ordinary, "same-commit", at=at + index - 5)
                lane_timing.record(project, lane, delayed, "same-commit", at=at)
            original = lane_timing.path().read_bytes()
            old = lane_timing.read()
            self.assertEqual(len(lane_timing.timeout_warnings(project, timeouts, [])), 2)
            with contextlib.redirect_stdout(StringIO()):
                for lane, (at, _, _, _) in diagnostic.items():
                    self.assertEqual(timing("exclude", lane, "--at", str(at), "--reason", f"interrupted {lane}"), 0)
            self.assertTrue(lane_timing.path().read_bytes().startswith(original))
            remote_rows = offload_host.timing_history(lane_timing.path().parent, project)
            self.assertEqual(remote_rows[:len(old)], old)
            self.assertEqual(lane_timing.baseline(project, "script-tests")["samples"], 6)
            with tempfile.TemporaryDirectory() as local, history(local):
                self.assertEqual([warning for warning in lane_timing.timeout_warnings(
                    project, timeouts, [("build-mac", remote_rows)]) if "less than twice" in warning], [])
                # A same-time pass on another Mac is still eligible.
                self.assertEqual(len(lane_timing.timeout_warnings(project, timeouts,
                                                                 [("build-mac", remote_rows), ("other", old)])), 2)
            for lane, (at, delayed, _, _) in diagnostic.items():
                with contextlib.redirect_stdout(StringIO()) as out:
                    self.assertEqual(timing("runs", lane, "--json"), 0)
                self.assertEqual([(row["time"], row["seconds"], row.get("timeoutCalibrationExcluded"))
                                  for row in json.loads(out.getvalue())["runs"] if row["time"] == at],
                                 [(at, delayed, f"interrupted {lane}")])

    def test_excluding_an_ambiguous_or_missing_old_pass_refuses_without_appending(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            self.project(directory, {"gate": {"command": ["true"]}})
            lane_timing.record("timed", "gate", 50, "one", at=10)
            lane_timing.record("timed", "gate", 90, "two", at=10)
            original = lane_timing.path().read_bytes()
            for at, count in ((10, 2), (11, 0)):
                with contextlib.redirect_stderr(StringIO()) as err, self.assertRaises(SystemExit) as stopped:
                    cli.main(["--project", directory, "timing", "exclude", "gate", "--at", str(at), "--reason", "why"])
                self.assertEqual(stopped.exception.code, 2)
                self.assertIn(f"matches {count} retained runs", err.getvalue())
            self.assertEqual(lane_timing.path().read_bytes(), original)

    def test_run_summary_warns_once_without_changing_the_pass(self):
        status, said, receipt = self.timed_run(100.4, 117)
        self.assertEqual(status, 0, said)
        self.assertIn("  tests: 3 passed, 0 failed, 0 skipped, 0 unmeasured", said)
        self.assertEqual(said.splitlines().count(self.run_warning), 1, said)
        self.assertEqual(receipt["timeoutWarning"], self.run_warning.removeprefix("  warning: "))

    def test_run_summary_is_quiet_at_exactly_half(self):
        status, said, receipt = self.timed_run(58.5, 117)
        self.assertEqual(status, 0, said)
        self.assertNotIn("timeoutWarning", receipt)
        self.assertNotIn("using more than half", said)
        status, said, _ = self.timed_run(59, 117)
        self.assertEqual(status, 0, said)
        self.assertIn("  warning: script-tests passed in 59.0s, using more than half of its 117s timeout", said)

    def test_run_summary_is_quiet_without_a_declared_limit(self):
        status, said, receipt = self.timed_run(4000, None)
        self.assertEqual(status, 0, said)
        self.assertNotIn("timeoutWarning", receipt)
        self.assertNotIn("using more than half", said)

    def test_a_run_that_fails_test_count_validation_keeps_no_warning(self):
        status, said, receipt = self.timed_run(100.4, 117, skipped=1)
        self.assertNotEqual(status, 0, said)
        self.assertEqual(receipt["outcome"], "unmeasured", receipt)
        self.assertNotIn("timeoutWarning", receipt)
        self.assertNotIn("using more than half", said)

    def timed_run(self, seconds, timeout, *, skipped=0):
        clock = Clock()
        def command(_argv, *, log_path, **_):
            clock.now += seconds
            outcome = f"OK (skipped={skipped})" if skipped else "OK"
            log_path.write_text(f"Ran 3 tests in 0.1s\n\n{outcome}\n")
            return 0
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory, \
                patch.object(cli, "time", wraps=time) as run_time, patch.object(processes, "run", side_effect=command):
            run_time.monotonic.side_effect = clock
            lane = {"command": ["true"], "minimumTests": 3, "exactTests": True}
            if timeout is not None: lane["timeout"] = timeout
            self.project(directory, {"script-tests": lane})
            status, said = self.run_lane(directory, "script-tests")
            receipt = json.loads((Path(directory) / ".build/queuekeeper/script-tests/source.json").read_text())
        return status, said, receipt


class TargetTests(unittest.TestCase):
    """vocaro/queuekeeper#367: any lane may state how long it is meant to take, and a run that ends past it warns."""
    project, run_lane = LaneRunTests.project, LaneRunTests.run_lane

    def parsed(self, **lane):
        return SettingTests.parsed(self, **lane)

    def test_a_target_is_a_positive_number_of_minutes_inside_the_lanes_timeout(self):
        self.assertEqual(self.parsed(targetMinutes=1.5, timeout=600)["targetMinutes"], 1.5)
        self.assertEqual(self.parsed(targetMinutes=120)["targetMinutes"], 120, "inside the default timeout")
        for lane, said in (({"targetMinutes": 0}, "positive number"), ({"targetMinutes": -1}, "positive number"),
                           ({"targetMinutes": "5"}, "positive number"), ({"targetMinutes": True}, "positive number"),
                           ({"targetMinutes": 11, "timeout": 600}, "test.targetMinutes 11 is past the lane's timeout "
                                                                   r"of 600s \(10m00s\)"),
                           ({"targetMinutes": 121}, "past the lane's default timeout of 7200s")):
            with self.subTest(lane=lane), self.assertRaisesRegex(ValueError, said): self.parsed(**lane)
        members = {"a": {"command": ["true"], "targetMinutes": 1}, "b": {"command": ["true"]}}
        lanes = config.parse(json.dumps({"schemaVersion": 1, "name": "test", "lanes": {
            **members, "both": {"parallel": ["a", "b"]}}}))["lanes"]
        self.assertEqual(lanes["a"]["targetMinutes"], 1, "a group's member takes a target of its own")
        with self.assertRaisesRegex(ValueError, "Lane group both takes only"):
            config.parse(json.dumps({"schemaVersion": 1, "name": "test", "lanes": {
                **members, "both": {"parallel": ["a", "b"], "targetMinutes": 1}}}))

    def test_a_preflight_lane_without_a_timeout_takes_a_target_inside_the_preflight_limit(self):
        """vocaro/queuekeeper#382: such a lane runs under the preflight limit, not the default timeout."""
        def parse(preflight, **lane):
            return config.parse(json.dumps({"schemaVersion": 1, "name": "test", "queue": {"preflight": preflight},
                                            "lanes": {"test": {"command": ["true"], **lane}}}))
        limit = config.PREFLIGHT_LIMIT / 60
        self.assertEqual(parse(["test"], targetMinutes=limit)["lanes"]["test"]["targetMinutes"], limit, "at the limit")
        parse(["test"], targetMinutes=1)
        parse(["test"], targetMinutes=limit + 1, timeout=1800)
        with self.assertRaisesRegex(ValueError, rf"test.targetMinutes {limit + 1:g} is past the {config.PREFLIGHT_LIMIT}s "
                                                "preflight limit test runs under, because queue.preflight lists it"):
            parse(["test"], targetMinutes=limit + 1)
        self.assertEqual(parse([], targetMinutes=limit + 1)["lanes"]["test"]["targetMinutes"], limit + 1,
                         "a lane the queue does not list as preflight keeps the default timeout")

    def test_the_schema_takes_a_target_on_a_lane(self):
        schema = json.loads((Path(cli.TOOLKIT_ROOT) / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        self.assertIn('"targetMinutes"', json.dumps(schema))
        self.assertIn("targetMinutes", config.LANE_KEYS)
        self.assertNotIn("targetMinutes", config.GROUP_KEYS)

    def test_a_pace_warns_once_past_its_target_and_not_inside_it(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            clock, live = Clock(), Path(tmp) / "lane.json.timing"
            pace = lane_timing.Pace("lint", {"targetMinutes": 2}, "P", live=live, clock=clock)
            self.assertIsNone(pace.base)
            clock.now = 120
            self.assertIsNone(pace.ended(), "a run that ends at its target says nothing")
            self.assertEqual(pace.summary(), {"targetSeconds": 120})
            clock.now = 150
            said = pace.ended()
            self.assertEqual(said, lane_timing.PREFIX + "warning: lint took 2m30s, past its target of 2m00s "
                                                        "(targetMinutes 2)")
            self.assertIsNone(pace.ended(), "once")
            self.assertEqual(pace.summary()["pastTarget"], said.removeprefix(lane_timing.PREFIX + "warning: "))
            found = lane_timing.live(Path(tmp) / "lane.json")
            self.assertEqual((found["state"], found["targetSeconds"]), ("slow", 120))
            self.assertEqual(merge_queue.timing_words({"timing": found}),
                             "warning: lint took 2m30s, past its target of 2m00s (targetMinutes 2)")
            untargeted = lane_timing.Pace("lint", {}, "P", live=None, clock=clock)
            clock.now = 10_000
            self.assertIsNone(untargeted.ended())
            self.assertIsNone(untargeted.summary(), "a lane without a target or baseline keeps no timing")

    def test_a_run_past_its_target_warns_with_its_lane_time_and_target(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            self.project(directory, {
                "slow": {"command": [sys.executable, "-c", "import time; time.sleep(1.5); print('Ran 1 test')"],
                         "targetMinutes": 0.01},
                "failing": {"command": [sys.executable, "-c", "import time, sys; time.sleep(1.5); sys.exit(1)"],
                            "targetMinutes": 0.01},
                "inside": {"command": [sys.executable, "-c", "print('Ran 1 test')"], "targetMinutes": 5},
                "plain": {"command": [sys.executable, "-c", "print('Ran 1 test')"]}})
            status, said = self.run_lane(directory, "slow")
            self.assertEqual(status, 0, "a target never fails a lane")
            warning = lane_timing.PREFIX + "warning: slow took "
            self.assertIn(warning, said)
            self.assertIn("past its target of 1s (targetMinutes 0.01)", said)
            build = Path(directory) / ".build/queuekeeper"
            self.assertTrue(lane_timing.found_in((build / "slow/run.log").read_text())[-1].startswith(warning))
            receipt = json.loads((build / "slow/source.json").read_text())
            self.assertEqual(receipt["timing"]["targetSeconds"], 0.6)
            self.assertIn("past its target", receipt["timing"]["pastTarget"])
            status, said = self.run_lane(directory, "failing")
            self.assertEqual(status, 1, said)
            self.assertIn(lane_timing.PREFIX + "warning: failing took ", said, "a failing run that ends past it warns")
            # Negative control: a run inside its target says nothing.
            status, said = self.run_lane(directory, "inside")
            self.assertEqual(status, 0, said)
            self.assertNotIn(lane_timing.PREFIX, said)
            self.assertEqual(lane_timing.found_in((build / "inside/run.log").read_text()), [])
            self.assertEqual(json.loads((build / "inside/source.json").read_text())["timing"], {
                "targetSeconds": 300, "seconds": unittest.mock.ANY})
            # A lane without a target is as it was: no warning, and no timing in its receipt.
            status, said = self.run_lane(directory, "plain")
            self.assertEqual(status, 0, said)
            self.assertNotIn(lane_timing.PREFIX, said)
            self.assertNotIn("timing", json.loads((build / "plain/source.json").read_text()))

    def test_a_groups_member_past_its_own_target_warns(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            wait = Path(tmp) / "both.json"
            self.project(directory, {
                "slow": {"command": [sys.executable, "-c", "import time; time.sleep(1.5); print('Ran 1 test')"],
                         "targetMinutes": 0.01},
                "quick": {"command": [sys.executable, "-c", "print('Ran 1 test')"], "targetMinutes": 5},
                "both": {"parallel": ["slow", "quick"]}})
            with patch.object(cli, "source_identity", return_value={"revision": "abc"}), \
                    patch.dict(os.environ, {"QUEUEKEEPER_LANE_WAIT": str(wait)}), \
                    contextlib.redirect_stdout(StringIO()) as out, contextlib.redirect_stderr(StringIO()) as error:
                status = cli.main(["--project", directory, "run", "--here", "both"])
            said = out.getvalue() + error.getvalue()
            self.assertEqual(status, 0, said)
            self.assertIn(lane_timing.PREFIX + "warning: slow took ", said)
            self.assertNotIn("quick took", said)
            lanes = Path(directory) / ".build/queuekeeper/both/lanes"
            self.assertIn("past its target", lane_timing.found_in((lanes / "slow.log").read_text())[-1])
            self.assertEqual(lane_timing.found_in((lanes / "quick.log").read_text()), [])
            self.assertEqual(json.loads((lanes / "slow.json").read_text())["timing"]["targetSeconds"], 0.6)
            live = lane_timing.live(wait)
            self.assertEqual((live["lane"], live["state"]), ("both", "slow"))
            self.assertIn("slow took ", live["words"])


class StaleCommandTests(unittest.TestCase):
    def test_qk_timing_stale_marks_lanes_and_show_reports_them(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "timed", "lanes": {
                "gate": {"command": ["true"], "timing": {"fail": "+25%"}}, "lint": {"command": ["true"]}}}))
            for index in range(5): lane_timing.record("timed", "gate", 60, at=index)
            with contextlib.redirect_stdout(StringIO()) as out:
                self.assertEqual(cli.main(["--project", directory, "timing", "show", "--json"]), 0)
            shown = {row["lane"]: row for row in json.loads(out.getvalue())["lanes"]}
            self.assertEqual(shown["gate"]["baseline"]["p90"], 60)
            self.assertIsNone(shown["gate"]["failSeconds"], "the threshold waits for minSamples")
            with contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()), \
                    self.assertRaises(SystemExit):
                cli.main(["--project", directory, "timing", "stale", "gate"])
            with contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()), \
                    self.assertRaises(SystemExit):
                cli.main(["--project", directory, "timing", "stale", "nope", "--reason", "x"])
            with contextlib.redirect_stdout(StringIO()) as out:
                self.assertEqual(cli.main(["--project", directory, "timing", "stale", "gate", "--reason",
                                           "moved the UI tests out"]), 0)
            self.assertIn("marked gate of timed stale", out.getvalue())
            self.assertIsNone(lane_timing.baseline("timed", "gate"))
            with contextlib.redirect_stdout(StringIO()) as out:
                self.assertEqual(cli.main(["--project", directory, "timing", "show"]), 0)
            self.assertIn("gate: no baseline yet", out.getvalue())
            self.assertIn("marked stale", out.getvalue())

    def test_the_budget_leaves_out_gate_runs_settled_before_the_stale_mark(self):
        config_ = {"lanes": {"gate": {"command": ["true"], "budgetMinutes": 1}}}
        entries = [{"state": "landed", "settled": 100 + index, "landedAs": f"c{index}",
                    "gate": {"seconds": 600, "workSeconds": 600}} for index in range(5)]
        self.assertTrue(budgets.gate_warnings(config_, entries))
        self.assertEqual(budgets.gate_warnings(config_, entries, stale=200), [])
        self.assertTrue(budgets.gate_warnings(config_, entries, stale=101))


class ShownTests(unittest.TestCase):
    def test_status_and_wait_show_the_executing_macs_baseline_before_a_warning(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            root = Path(tmp)
            there, here = root / "there.json", root / "here.json"
            lane_timing.Pace("gate", {}, "P", live=Path(str(there) + lane_timing.LIVE))
            self.assertIsNone(lane_timing.live(there), "a lane with no baseline publishes no timing estimate")
            for seconds in [55, 60, 65, 70, 90]: lane_timing.record("P", "gate", seconds)
            lane_timing.Pace("gate", {}, "P", live=Path(str(there) + lane_timing.LIVE))
            with patch.dict(os.environ, {lane_wait.VARIABLE: str(here)}):
                lane_wait.relayed(json.dumps({"timing": offload_host.timing_state(there)}), "worker")
            found = lane_timing.live(here, lane="gate")
            self.assertNotIn("startedMonotonic", found, "another Mac's monotonic clock has no meaning here")
            self.assertIsNone(lane_timing.live(here, lane="another-lane"), "provisioning can share the wait path")
            self.assertEqual((found["state"], found["usualLowSeconds"], found["usualHighSeconds"], found["samples"]),
                             ("baseline", 65, 90, 5))
            gate = {"lane": "gate", "began": 1, "entries": ["e1"], "mac": "worker", "timing": found}
            state = {"round": "r1", "entries": ["e1"], "gates": {"batch": gate}}
            expected = "timing: gate: usually 1m over 5 passing runs on that Mac"
            self.assertIn(expected, "\n".join(merge_queue.round_lines(state, at=2)))
            self.assertIn(expected, merge_queue.situation(None, {"id": "e1", "state": "testing"}, state, at=2)[1])
            self.assertIsNone(merge_queue.remaining_work(gate))

    def test_remaining_work_uses_the_local_lanes_work_start_and_stops_at_its_p90(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            wait = Path(tmp) / "gate.json"
            clock = Clock()
            clock.now = 100
            for seconds in [55, 60, 65, 70, 90]: lane_timing.record("P", "gate", seconds)
            lane_timing.Pace("gate", {"timing": {"warn": False}}, "P", clock=clock,
                             live=Path(str(wait) + lane_timing.LIVE))
            gate = {"lane": "gate", "began": 1, "entries": ["e1"], "mac": "this Mac",
                    "timing": lane_timing.live(wait)}
            state = {"round": "r1", "entries": ["e1"], "gates": {"batch": gate}}
            entry = {"id": "e1", "state": "testing"}
            with patch.object(lane_timing.time, "monotonic", clock):
                clock.now = 120
                self.assertEqual(merge_queue.remaining_work(gate), {"low": 45, "high": 70})
                self.assertIn("roughly 1m of lane work left", "\n".join(merge_queue.round_lines(state, at=1000)))
                key, said = merge_queue.situation(None, entry, state, at=1000)
                self.assertIn("roughly 1m of lane work left", said)
                for unavailable in ({"mac": None}, {"mac": "worker"}, {"waiting": "admission"}, {"lane": "other"},
                                    {"timing": None}, {"timing": {**gate["timing"], "lanes": {}}}):
                    self.assertIsNone(merge_queue.remaining_work({**gate, **unavailable}))
                clock.now = 170
                after_median, said = merge_queue.situation(None, entry, state, at=1000)
                self.assertEqual(after_median, key, "countdown changes do not print new wait lines")
                self.assertIn("roughly <1m of lane work left", said)
                clock.now = 190
                self.assertIsNone(merge_queue.remaining_work(gate))
                self.assertNotIn("lane work left", merge_queue.situation(None, entry, state, at=1000)[1])

    def test_status_and_wait_show_a_running_gates_timing(self):
        gate = {"lane": "gate", "began": 0, "entries": ["e1"], "mac": "this Mac",
                "timing": {"state": "slow", "words": "gate is taking longer than usual (usually 8m–10m, 2m over)"}}
        state = {"round": "r1", "entries": ["e1"], "gates": {"batch": gate}}
        self.assertIn("timing: warning: gate is taking longer than usual (usually 8m–10m, 2m over)", "\n".join(merge_queue.round_lines(state, at=1)))
        key, words = merge_queue.situation(None, {"id": "e1", "state": "testing"}, state, at=1)
        self.assertIn("timing: warning: gate is taking longer than usual (usually 8m–10m, 2m over)", words)
        quiet = {**state, "gates": {"batch": {**gate, "timing": None}}}
        self.assertNotEqual(key, merge_queue.situation(None, {"id": "e1", "state": "testing"}, quiet, at=1)[0],
                            "a new warning is a new situation, which queue wait prints")

    def test_results_name_the_timing_lines_each_once(self):
        text = "\n".join(["x", lane_timing.PREFIX + "warning: gate has run 2m", "y",
                          lane_timing.PREFIX + "warning: gate has run 2m",
                          lane_timing.NOTICE_PREFIX + "gate reached its timeout: do not raise it"])
        self.assertEqual(lane_timing.found_in(text), [lane_timing.PREFIX + "warning: gate has run 2m",
                                                      lane_timing.NOTICE_PREFIX + "gate reached its timeout: do not raise it"])
        self.assertTrue(hasattr(agent_results, "lane_timing"))

    def test_a_relayed_record_is_written_beside_this_macs_wait_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            wait = Path(tmp) / "gate.json"
            lane_timing.relayed({"lane": "gate", "state": "slow", "words": "past"}, str(wait))
            self.assertEqual(lane_timing.live(wait)["words"], "past")
            self.assertIsNone(lane_timing.live(wait, since=lane_timing.time.time() + 60))


class EveryMacTests(unittest.TestCase):
    """`qk timing show|runs --all-macs|--host` (vocaro/queuekeeper#478), with fake Macs: the second's history is read
    through remote.ask's timingHistory, as doctor reads it."""
    lane = "gate"

    def macs(self, directory, other):
        (Path(directory) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "timed", "lanes": {
            self.lane: {"command": ["true"], "timeout": 4000}, "lint": {"command": ["true"]}}}))
        def ask(host, request):
            self.assertEqual((host, request.get("timingProject")), ("second", "timed"))
            with patch.object(offload_host, "admission_directory", return_value=other):
                return offload_host.answer(request)
        return farm_fixture.only(farm_fixture.mac("second", "Second-Mac")), \
            patch.object(remote, "connection", return_value={}), patch.object(remote, "reachable"), \
            patch.object(remote, "ask", side_effect=ask), \
            patch.object(offload_host, "toolchain", side_effect=lambda _: {})

    def run_cli(self, directory, *arguments):
        with contextlib.redirect_stdout(StringIO()) as out:
            status = cli.main(["--project", directory, "timing", *arguments])
        return status, out.getvalue()

    def test_each_mac_lists_its_runs_as_doctor_reads_them(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            other = Path(directory) / "second"
            other.mkdir()
            for at in range(6): lane_timing.record("timed", self.lane, 1350 - at, at=at + 1)
            with history(str(other)):
                for at in range(5): lane_timing.record("timed", self.lane, 1500 + at * 15, at=at + 2)
                lane_timing.record("timed", self.lane, 1500, at=1)
                lane_timing.record("other", self.lane, 9999, at=9)
            with contextlib.ExitStack() as stack:
                for each in self.macs(directory, other): stack.enter_context(each)
                status, out = self.run_cli(directory, "runs", self.lane, "--all-macs", "--json")
                self.assertEqual(status, 0)
                macs = {mac["mac"]: mac for mac in json.loads(out)["macs"]}
                self.assertEqual(set(macs) - {offload_host.mac_name()}, {"Second-Mac"})
                self.assertEqual(macs["Second-Mac"]["longestSeconds"], 1560)
                self.assertEqual(macs[offload_host.mac_name()]["longestSeconds"], 1350)
                self.assertEqual(len(macs["Second-Mac"]["runs"]), 6, "another project's run is not listed")
                # Marked stale on this Mac, the mark applies to the other Mac's runs too, as doctor applies it.
                lane_timing.mark_stale("timed", [self.lane], "moved the tests", at=3.5)
                status, out = self.run_cli(directory, "runs", self.lane, "--all-macs", "--json")
                macs = {mac["mac"]: mac for mac in json.loads(out)["macs"]}
                self.assertFalse(macs["Second-Mac"]["judged"])
                self.assertEqual(macs["Second-Mac"]["samples"], 3)
                self.assertEqual(sum("stale" in run for run in macs["Second-Mac"]["runs"]), 3)
                status, out = self.run_cli(directory, "runs", self.lane, "--host", "Second-Mac")
                self.assertIn("on Second-Mac:", out)
                self.assertIn("before its stale mark", out)
                self.assertIn("nothing here yet: 3 eligible passing runs", out)
                self.assertNotIn("(this Mac)", out)

    def test_it_agrees_with_what_doctor_judges(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp):
            for at in range(25): lane_timing.record("timed", self.lane, 100 + at, at=at + 1)
            lane_timing.record("timed", self.lane, 999, at=30)
            lane_timing.append({"event": "timeout-exclusion", "time": 31, "project": "timed", "lane": self.lane,
                                "runTime": 30, "seconds": 999, "reason": "paused"})
            entries = lane_timing.read()
            found = lane_timing.judged_runs("timed", self.lane, entries, {})
            eligible = lane_timing.recent_runs("timed", self.lane, entries, None, for_timeout=True)
            self.assertEqual([run["seconds"] for run in found["runs"] if "countedForTimeout" in run], eligible)
            self.assertEqual(found["longestSeconds"], max(eligible))
            self.assertEqual(found["runs"][-1]["timeoutCalibrationExcluded"], "paused")

    def test_a_mac_that_cannot_be_reached_is_named_and_the_rest_are_still_shown(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            for at in range(5): lane_timing.record("timed", self.lane, 60, at=at + 1)
            (Path(directory) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "timed",
                "lanes": {self.lane: {"command": ["true"]}}}))
            with farm_fixture.only(farm_fixture.mac("second", "Second-Mac")), \
                    patch.object(remote, "connection", return_value={}), \
                    patch.object(remote, "reachable", side_effect=remote.Unreachable("it did not answer", "wake it")):
                status, out = self.run_cli(directory, "show", "--all-macs")
            self.assertEqual(status, 0)
            self.assertIn("Second-Mac: not read: it did not answer", out)
            self.assertIn("usually", out)

    def test_an_unknown_host_is_refused_and_this_mac_by_name_reads_no_other(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "timed",
                "lanes": {self.lane: {"command": ["true"]}}}))
            with farm_fixture.only(farm_fixture.mac("second", "Second-Mac")), \
                    patch.object(remote, "timing_histories") as asked:
                with contextlib.redirect_stderr(StringIO()) as said, self.assertRaises(SystemExit):
                    self.run_cli(directory, "runs", self.lane, "--host", "nope")
                self.assertIn("no Mac named nope", said.getvalue())
                status, out = self.run_cli(directory, "runs", self.lane, "--host", offload_host.mac_name())
                self.assertEqual(status, 0)
                asked.assert_not_called()

    def test_a_local_run_records_its_work_time_in_its_receipt(self):
        with tempfile.TemporaryDirectory() as tmp, history(tmp), tempfile.TemporaryDirectory() as directory:
            LaneRunTests.project(self, directory, {"slowish": {"command": [sys.executable, "-c", "import time; time.sleep(0.3)"]}})
            status, said = LaneRunTests.run_lane(self, directory, "slowish")
            self.assertEqual(status, 0, said)
            receipt = json.loads((Path(directory) / ".build/queuekeeper/slowish/source.json").read_text())
            self.assertGreaterEqual(receipt["workSeconds"], 0.3)
            self.assertLess(receipt["workSeconds"], 30)
            with patch.object(remote, "store", return_value=Path(tmp) / "kept"), patch.object(remote, "keep") as kept:
                remote.keep_here(directory, "slowish", {**receipt, "ranOn": remote.HERE,
                                                        "project": {"revision": "abc", "workingChangesSHA256": remote.CLEAN},
                                                        "toolkit": {"workingChangesSHA256": remote.CLEAN}}, 0)
            self.assertEqual(kept.call_args.args[2]["result"]["phases"], {"work": receipt["workSeconds"]})


if __name__ == "__main__":
    unittest.main()

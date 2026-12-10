"""A lane declares its width: admission counts it as that many guaranteed slots (vocaro/queuekeeper#494)."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 - keeps the tests off the real host

from queuekeeper import config, offload_host, remote, resources


def quiet():
    return contextlib.redirect_stderr(StringIO())


class WidthTests(unittest.TestCase):
    """A private admission namespace: four guaranteed slots, six in all."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(root / "slots"), "HEAVY_SLOTS": "4",
            "HEAVY_SLOTS_MAX": "6", "HEAVY_POLL_SECONDS": "0.01", "HEAVY_SETTLE_SECONDS": "0",
            "QUEUEKEEPER_GATE_LOCK_FILE": str(root / "gate")})
        self.env.start()
        self.saved = os.environ.pop(resources.TOKEN, None)
        os.environ.pop("HEAVY_BUSY_LIMIT", None)
        for patcher in [patch.object(resources, "cpu_busy", return_value=(10.0, 15.0)),
                        patch.object(resources, "memory_level", return_value=1),
                        patch.object(offload_host, "cpu_busy", return_value=10.0)]:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        if self.saved is not None: os.environ[resources.TOKEN] = self.saved
        else: os.environ.pop(resources.TOKEN, None)
        self.env.stop()
        self.temp.cleanup()

    def slots(self, admission):
        return [slot for slot, _fd in admission.descriptors]

    def test_a_wide_lane_takes_its_width_in_guaranteed_slots_and_leaves_the_rest_open(self):
        with quiet(), resources.Admission("wide", width=2, timeout=0) as wide:
            self.assertEqual((wide.wide, wide.whole_host, self.slots(wide)), (2, False, [0, 1]))
            owner = json.loads(wide.guard.read_text())["owners"][wide.identity]
            # It says whole-host too, which a toolkit that does not know widths reads as the safe whole-host lane.
            self.assertEqual((owner["wholeHost"], owner["width"]), (True, 2))
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                with resources.Admission("one", timeout=0) as one: self.assertEqual(self.slots(one), [2])
                with resources.Admission("two", timeout=0) as two: self.assertEqual(self.slots(two), [2])

    def test_one_slot_work_waits_for_a_wide_lane_but_not_for_the_slots_beyond_the_guaranteed_ones(self):
        with quiet(), resources.Admission("wide", width=2, timeout=0):
            with patch.dict(os.environ), contextlib.ExitStack() as stack:
                os.environ.pop(resources.TOKEN)
                one = stack.enter_context(resources.Admission("one", timeout=0))
                os.environ.pop(resources.TOKEN)
                two = stack.enter_context(resources.Admission("two", timeout=0))
                os.environ.pop(resources.TOKEN)
                # Every guaranteed slot is busy now, and the host shows spare capacity beyond them: a wide lane
                # keeps those, as a whole-host lane does, since its load dips between its phases.
                with self.assertRaisesRegex(TimeoutError, "wide, a lane 2 slots wide, runs here and keeps the slots beyond"):
                    with resources.Admission("three", timeout=0): self.fail("admitted beside a wide lane")
                self.assertEqual((self.slots(one), self.slots(two)), ([2], [3]))

    def test_a_wide_lane_waits_for_its_slots_and_says_how_many_are_missing(self):
        with quiet(), resources.Admission("first", width=3, timeout=0):
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                with self.assertRaisesRegex(TimeoutError, "a lane 2 slots wide needs 2 of the guaranteed slots "
                                                          "\\(HEAVY_SLOTS=4\\) free, and 1 more is busy"):
                    with resources.Admission("second", width=2, timeout=0): self.fail("admitted")
                with resources.Admission("third", width=1, timeout=0) as third: self.assertEqual(self.slots(third), [3])

    def test_a_width_that_reaches_the_guaranteed_slots_is_a_whole_host_lane(self):
        for asked in (4, 9):
            with self.subTest(width=asked), quiet(), resources.Admission("gate", width=asked, timeout=0) as gate:
                self.assertEqual((gate.whole_host, gate.wide, self.slots(gate)), (True, 0, [0, 1, 2, 3]))
                owner = json.loads(gate.guard.read_text())["owners"][gate.identity]
                self.assertNotIn("width", owner)
        with quiet(), resources.Admission("gate", width=3, timeout=0) as gate:
            self.assertEqual((gate.whole_host, gate.wide), (False, 3))
        with patch.dict(os.environ, {"HEAVY_SLOTS": "3"}), quiet(), resources.Admission("gate", width=3, timeout=0) as gate:
            self.assertEqual((gate.whole_host, gate.wide), (True, 0))

    def test_a_width_of_one_is_ordinary_and_a_bad_width_is_refused(self):
        with quiet(), resources.Admission("one", width=1, timeout=0) as one:
            self.assertEqual((one.ordinary, self.slots(one)), (True, [0]))
        for bad in (0, -1, True, "2", 1.5):
            with self.subTest(width=bad), self.assertRaises(ValueError): resources.Admission("bad", width=bad)

    def test_a_waiting_wide_lane_keeps_the_guaranteed_slots_from_later_work(self):
        with quiet(), resources.Admission("holder", width=3, timeout=0):
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                waiting = resources.Admission("wide", width=2, place=resources.Place(), timeout=0)
                with self.assertRaises(TimeoutError): waiting.__enter__()
                queue = json.loads((waiting.directory / resources.QUEUE).read_text())["waiters"]
                record = next(waiter for waiter in queue if waiter["identity"] == waiting.queued_as)
                self.assertEqual((record["wholeHost"], record["width"], "ordinary" in record), (True, 2, False))
                # The slot that is free is kept for it, so later one-slot work does not take it.
                with self.assertRaisesRegex(TimeoutError, "kept for a whole-host lane queued ahead of it: wide"):
                    with resources.Admission("later", timeout=0): self.fail("admitted ahead of a wide lane")

    def test_a_running_whole_host_lane_still_holds_everything(self):
        with quiet(), resources.Admission("gate", whole_host=True, timeout=0):
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                with self.assertRaisesRegex(TimeoutError, "it waits behind a whole-host lane holding the host"):
                    with resources.Admission("one", timeout=0): self.fail("admitted")
                with self.assertRaisesRegex(TimeoutError, "needs 2 of the guaranteed slots"):
                    with resources.Admission("wide", width=2, timeout=0): self.fail("admitted")

    def test_the_journal_and_the_waiting_report_name_the_width(self):
        with quiet(), resources.Admission("wide", width=2, timeout=0): pass
        entries, _unreadable = resources.read_log()
        admitted = next(entry for entry in entries if entry["event"] == "admitted")
        self.assertEqual((admitted["width"], admitted.get("wholeHost")), (2, None))
        self.assertEqual(resources.wait_scope(admitted), "wide")
        lines = []
        resources.report(out=lines.append, wait_breakdown=True)
        self.assertTrue(any(line.startswith("wide: 1 admitted") for line in lines), lines)

    def test_admissions_now_reads_a_wide_holder_as_wide_and_not_whole_host(self):
        with quiet(), resources.Admission("wide", width=2, timeout=0):
            reading = offload_host.capacity()
            self.assertEqual(reading["wholeHost"], [])
            self.assertEqual(reading["wide"], [{"label": "wide", "width": 2}])
            self.assertEqual(sorted(reading["busy"]), [0, 1])

    def test_placement_needs_the_declared_width_free_on_a_mac(self):
        reading = {"slots": 4, "slotsMax": 6, "busy": [0, 1], "cpuBusy": 10.0, "busyLimit": 90.0, "load": 0.0,
                   "wholeHost": [], "exclusive": [], "kept": None, "queuedExclusive": None, "sinceAdmission": 99,
                   "settle": 0, "memory": 1}
        self.assertIsNone(remote.spare(reading, "this Mac", width=2))
        self.assertIn("a lane 3 slots wide needs 3 of the guaranteed slots of this Mac (HEAVY_SLOTS=4) free, and 2 are busy",
                      remote.spare(reading, "this Mac", width=3))
        # A width that reaches the Mac's guaranteed slots is a whole-host lane there.
        self.assertIn("a whole-host lane needs every guaranteed slot", remote.spare(reading, "this Mac", width=4))
        self.assertIn("kept for a whole-host lane queued ahead", remote.spare({**reading, "kept": "gate"}, "this Mac", width=2))
        self.assertIsNone(remote.spare({**reading, "wide": [{"label": "other", "width": 2}], "busy": [0, 1]}, "m", width=2))


class WidthConfigurationTests(unittest.TestCase):
    def parse(self, lanes):
        return config.parse(json.dumps({"schemaVersion": 1, "name": "example", "lanes": lanes}))

    def test_a_lane_declares_a_width_or_reads_it_from_its_unittest_jobs(self):
        lanes = {"gate": {"command": ["qk", "unittest", "-s", "tests", "--jobs", "6"], "resource": "heavy", "width": "jobs"},
                 "other": {"command": ["python3", "scripts/qk", "unittest", "-j3"], "resource": "heavy", "width": "jobs"},
                 "plain": {"command": ["scripts/lane/qk", "unittest"], "resource": "heavy", "width": "jobs"},
                 "fixed": {"command": ["true"], "resource": "heavy", "width": 2},
                 "none": {"command": ["true"], "resource": "heavy"}}
        self.parse(lanes)
        self.assertEqual([config.lane_width(lanes[name]) for name in lanes], [6, 3, 4, 2, None])

    def test_a_group_reads_its_width_from_its_jobs(self):
        lanes = {"a": {"command": ["true"]}, "b": {"command": ["true"]}, "c": {"command": ["true"]},
                 "group": {"parallel": ["a", "b", "c"], "jobs": 2, "resource": "heavy", "width": "jobs"},
                 "all": {"parallel": ["a", "b", "c"], "resource": "heavy", "width": "jobs"}}
        self.parse(lanes)
        self.assertEqual((config.lane_width(lanes["group"]), config.lane_width(lanes["all"])), (2, 3))

    def test_a_whole_host_lane_has_no_width(self):
        self.assertIsNone(config.lane_width({"command": ["true"], "wholeHost": True, "width": 3}))

    def test_bad_widths_are_refused(self):
        heavy = {"command": ["true"], "resource": "heavy"}
        cases = [({**heavy, "width": 0}, "must be a whole number"), ({**heavy, "width": True}, "must be a whole number"),
                 ({**heavy, "width": "all"}, "must be a whole number"),
                 ({**heavy, "width": "jobs"}, "needs a lane whose command is `qk unittest`"),
                 ({**heavy, "width": 2, "wholeHost": True}, "say one"),
                 ({"command": ["true"], "resource": "self", "width": 2}, "needs a heavy lane"),
                 ({"command": ["true"], "resource": "exclusive", "width": 2}, "needs a heavy lane")]
        for lane, message in cases:
            with self.subTest(lane=lane), self.assertRaisesRegex(ValueError, message): self.parse({"gate": lane})

    def test_a_group_that_runs_a_wide_lane_needs_at_least_its_width_or_the_whole_host(self):
        wide = {"command": ["true"], "resource": "heavy", "width": 3}
        with self.assertRaisesRegex(ValueError, "3 slots wide"):
            self.parse({"wide": wide, "group": {"parallel": ["wide"], "resource": "heavy"}})
        with self.assertRaisesRegex(ValueError, "3 slots wide"):
            self.parse({"wide": wide, "group": {"parallel": ["wide"], "resource": "heavy", "width": 2}})
        self.parse({"wide": wide, "group": {"parallel": ["wide"], "resource": "heavy", "width": 3}})
        self.parse({"wide": wide, "group": {"parallel": ["wide"], "resource": "heavy", "wholeHost": True}})


if __name__ == "__main__":
    unittest.main()

"""A lane declares its width: admission counts it as that many guaranteed slots (vocaro/queuekeeper#494)."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, call, patch

import host_isolation  # noqa: F401 - keeps the tests off the real host

from queuekeeper import config, offload_host, remote, resources
from test_support import farm as farm_fixture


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

    def test_one_slot_work_fills_the_slots_a_wide_lane_leaves_free_and_no_more(self):
        with quiet(), resources.Admission("wide", width=2, timeout=0):
            with patch.dict(os.environ), contextlib.ExitStack() as stack:
                admitted = []
                # Two guaranteed slots and two beyond them are left of the six: the wide lane counts as two of them.
                for name in ("one", "two", "three", "four"):
                    os.environ.pop(resources.TOKEN, None)
                    admitted.append(self.slots(stack.enter_context(resources.Admission(name, timeout=0))))
                self.assertEqual(admitted, [[2], [3], [4], [5]])
                os.environ.pop(resources.TOKEN, None)
                with self.assertRaisesRegex(TimeoutError, "so is every slot up to"):
                    with resources.Admission("five", timeout=0): self.fail("admitted past every slot")

    def test_a_wide_lane_waits_for_its_slots_and_says_how_many_are_missing(self):
        with quiet(), resources.Admission("first", width=3, timeout=0):
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                with self.assertRaisesRegex(TimeoutError, "a lane 2 slots wide needs 2 of the guaranteed slots "
                                                          "\\(HEAVY_SLOTS=4\\) free, and 1 more is busy"):
                    with resources.Admission("second", width=2, timeout=0): self.fail("admitted")
                with resources.Admission("third", width=1, timeout=0) as third: self.assertEqual(self.slots(third), [3])

    def test_a_width_that_reaches_every_slot_is_a_whole_host_lane(self):
        for asked in (6, 9):
            with self.subTest(width=asked), quiet(), resources.Admission("gate", width=asked, timeout=0) as gate:
                self.assertEqual((gate.whole_host, gate.wide, self.slots(gate)), (True, 0, [0, 1, 2, 3]))
                owner = json.loads(gate.guard.read_text())["owners"][gate.identity]
                self.assertNotIn("width", owner)
        with patch.dict(os.environ, {"HEAVY_SLOTS": "3", "HEAVY_SLOTS_MAX": "3"}), quiet(), \
                resources.Admission("gate", width=3, timeout=0) as gate:
            self.assertEqual((gate.whole_host, gate.wide), (True, 0))

    def test_a_width_past_the_guaranteed_slots_takes_them_all_and_slots_beyond_and_leaves_the_rest_open(self):
        with quiet(), resources.Admission("gate", width=5, timeout=0) as gate:
            self.assertEqual((gate.whole_host, gate.wide, self.slots(gate)), (False, 5, [0, 1, 2, 3, 4]))
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                # The one slot it leaves is open to one-slot work, and no more.
                with resources.Admission("one", timeout=0) as one:
                    self.assertEqual(self.slots(one), [5])
                    os.environ.pop(resources.TOKEN)
                    with self.assertRaisesRegex(TimeoutError, "so is every slot up to"):
                        with resources.Admission("two", timeout=0): self.fail("admitted past every slot")

    def test_a_lane_wider_than_the_guaranteed_slots_waits_for_its_slots_beyond_them_and_takes_none_unless_it_has_all(self):
        with quiet(), resources.Admission("holder", timeout=0) as holder:
            self.assertEqual(self.slots(holder), [0])
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                with self.assertRaisesRegex(TimeoutError, "needs 4 of the guaranteed slots .* free, and 1 more is busy"):
                    with resources.Admission("gate", width=5, timeout=0): self.fail("admitted")
        # Beyond the guaranteed slots a busy CPU refuses it as it refuses one-slot work, and it keeps nothing meanwhile.
        with patch.object(resources, "cpu_busy", return_value=(95.0, 95.0)), quiet():
            with self.assertRaisesRegex(TimeoutError, "a lane 5 slots wide has the guaranteed slots and needs 1 beyond them"):
                with resources.Admission("gate", width=5, timeout=0): self.fail("admitted")
            with resources.Admission("one", timeout=0) as one: self.assertEqual(self.slots(one), [0])

    def test_a_lane_wider_than_the_guaranteed_slots_waits_for_its_slots_beyond_them(self):
        with quiet(), resources.Admission("holder", timeout=0) as holder:
            self.assertEqual(self.slots(holder), [0])
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                with self.assertRaisesRegex(TimeoutError, "needs 4 of the guaranteed slots .* free, and 1 more is busy"):
                    with resources.Admission("gate", width=5, timeout=0): self.fail("admitted")
        with quiet(), contextlib.ExitStack() as stack:
            for index in range(2):
                with patch.dict(os.environ):
                    os.environ.pop(resources.TOKEN, None)
                    stack.enter_context(resources.Admission(f"filler{index}", timeout=0))
            # Four guaranteed slots, and two beyond them taken by work already running.
            self.assertTrue(True)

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
                # The slot that is free is kept for it, so later one-slot work goes beyond the guaranteed ones.
                with resources.Admission("later", timeout=0) as later: self.assertEqual(self.slots(later), [4])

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
        # A width that reaches every slot of the Mac is a whole-host lane there.
        self.assertIn("a whole-host lane needs every guaranteed slot", remote.spare(reading, "this Mac", width=6))
        # Wider than the guaranteed slots, it needs all of them free and the rest of its width beyond them.
        self.assertIn("a lane 5 slots wide needs 4 of the guaranteed slots", remote.spare(reading, "this Mac", width=5))
        free = {**reading, "busy": []}
        self.assertIsNone(remote.spare(free, "this Mac", width=5))
        self.assertIn("needs 1 slots of this Mac beyond the guaranteed ones free, and 2 of those up to",
                      remote.spare({**free, "busy": [4, 5]}, "this Mac", width=5))
        self.assertIn("kept for a whole-host lane queued ahead", remote.spare({**reading, "kept": "gate"}, "this Mac", width=2))
        self.assertIsNone(remote.spare({**reading, "wide": [{"label": "other", "width": 2}], "busy": [0, 1]}, "m", width=2))


class WidthPlaceTests(unittest.TestCase):
    """A lane that waits takes a place in the queue of each Mac where its width makes it a whole-host lane, as a lane
    that says "wholeHost" does on every Mac (vocaro/queuekeeper#690). Until then only "wholeHost" gave a place, so a
    gate that declared `"width": "jobs"` with eight jobs was a whole-host lane to each Mac's admission and to
    placement, and held a place on neither: on 2026-12-24 and 12-25 another Mac admitted 88 one-slot runs that had
    asked after a waiting gate."""

    # As this repository's gate declares itself: eight processes side by side.
    GATE = {"command": ["python3", "scripts/qk", "unittest", "-s", "tests", "--jobs", "8"], "resource": "heavy", "width": "jobs"}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(Path(self.temp.name) / "slots"),
                                      "QUEUEKEEPER_GATE_LOCK_FILE": str(Path(self.temp.name) / "gate")})
        env.start()
        self.addCleanup(env.stop)

    @staticmethod
    def reading(maximum):
        """A Mac's capacity reading with a guaranteed slot busy: no room for a lane that needs them all."""
        return {"slots": 3, "slotsMax": maximum, "busy": [0], "busyLimit": 75, "labels": [], "takesSet": [],
                "takes": {"wholeHost": True, "exclusive": True, "model": True, "foreground": False},
                "settingsFile": "/Users/builder/Library/Application Support/queuekeeper/mac-settings.json"}

    @contextlib.contextmanager
    def waiting(self, lane, readings):
        """The offer of a lane that waits here, as overflow has it once this Mac's admission gave it a place, and
        what reads the Macs: readings, each Mac's by its SSH destination."""
        offered = remote.lane_offer(".", {"lanes": {"gate": lane}}, "gate", [], None, True, False, None, tuple(readings))
        offered.place, offered.label = resources.Place(), "Example gate"
        with farm_fixture.only(*readings), patch.object(remote, "reachable"), quiet(), \
                patch.object(remote, "capacity_there", side_effect=lambda host, **options: readings[host]):
            yield offered

    def turn(self, places):
        """The Macs whose place one turn of the keeper takes or renews."""
        with patch.object(places, "_renew") as renew, patch.object(places.ended, "wait", return_value=True):
            places._keep()
        return [taken.args[0] for taken in renew.call_args_list]

    def test_a_lane_whose_width_reaches_every_slot_of_a_mac_takes_its_place_there_and_on_no_wider_mac(self):
        # The lane is eight wide: a whole-host lane on a Mac of seven slots, and a wide one on a Mac of twelve.
        with self.waiting(self.GATE, {"mini": self.reading(7), "studio": self.reading(12)}) as offered:
            # Until a Mac was read, nothing says what the lane is there, and it takes no place.
            self.assertIsNone(remote.places_for(offered, False))
            with self.assertRaises(remote.Loaded): offered.attempt(skip_busy=True)
            places = remote.places_for(offered, False)
            self.assertIsNotNone(places, "a lane that is a whole-host lane on mini by its width took no place")
            self.assertEqual((places.identity, places.started), (offered.place.identity, offered.place.started))
            self.assertEqual(self.turn(places), ["mini"])
            # Its record there says that its width asks for the whole Mac (vocaro/queuekeeper#735).
            self.assertEqual(places.source, {"slotSource": "laneWidth", "askedWidth": 8, "foreground": False})
            # The project's checkouts there go with the place, as with a "wholeHost" lane's (#635).
            self.assertEqual(places.checkout_pool["count"], remote.CHECKOUTS)

    def test_a_mac_read_later_gets_its_place_then_and_one_whose_slots_outgrow_the_lane_loses_it(self):
        readings = {"mini": self.reading(7), "studio": self.reading(12)}
        with self.waiting(self.GATE, readings) as offered:
            with self.assertRaises(remote.Loaded): offered.attempt(skip_busy=True)
            places = remote.places_for(offered, False)
            # The second Mac's owner lowers its slots to the lane's width, which the next reading says.
            readings["studio"] = self.reading(8)
            with self.assertRaises(remote.Loaded): offered.attempt(skip_busy=True)
            self.assertEqual(self.turn(places), ["mini", "studio"])
            # The first Mac's owner raises its slots past the lane's width: a wide lane there, it gives up its place.
            readings["mini"] = self.reading(16)
            with self.assertRaises(remote.Loaded): offered.attempt(skip_busy=True)
            places.holders["mini"] = holder = MagicMock()
            with patch("sys.stderr", new_callable=StringIO) as said:
                self.assertEqual(self.turn(places), ["studio"])
            self.assertNotIn("mini", places.holders)
            self.assertEqual(holder.stdin.write.call_args, call(b"leave\n"))
            self.assertIn("gate gives up its place in mini's queue now that its width no longer reaches every slot of "
                          "that Mac", said.getvalue())

    def test_a_mac_that_declines_the_lane_is_left_out_unless_the_caller_names_the_macs(self):
        with self.waiting(self.GATE, {"mini": self.reading(7), "studio": self.reading(7)}) as offered:
            with self.assertRaises(remote.Loaded): offered.attempt(skip_busy=True)
            offered.unfit["studio"] = "its toolchain is being repaired"
            self.assertEqual(remote.places_for(offered, False).hosts, ("mini",))
            # A bisect's wait names them, and leaves out a Mac that declines the lane each time it holds the places,
            # so that the Mac has its place again once it takes the lane (wait_beside).
            self.assertEqual(remote.places_for(offered, False, ("mini", "studio")).hosts, ("mini", "studio"))

    def test_a_lane_narrower_than_every_mac_takes_no_place(self):
        with self.waiting({**self.GATE, "width": 4}, {"mini": self.reading(7), "studio": self.reading(12)}) as offered:
            with self.assertRaises(remote.Loaded): offered.attempt(skip_busy=True)
            self.assertIsNone(remote.places_for(offered, False))

    def test_a_lane_that_says_whole_host_takes_its_place_on_every_mac_unread(self):
        lane = {"command": ["true"], "resource": "heavy", "wholeHost": True}
        with self.waiting(lane, {"mini": self.reading(7), "studio": self.reading(12)}) as offered:
            self.assertEqual(self.turn(remote.places_for(offered, False)), ["mini", "studio"])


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

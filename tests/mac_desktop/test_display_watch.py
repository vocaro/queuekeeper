"""A "display": true lane is watched for its display turning off while it runs (vocaro/queuekeeper#551).

Every reading is injected or recorded: no test puts a real display to sleep."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401  Keeps every test out of the host's heavy-work admission.
from queuekeeper import cli, plugins, processes
from queuekeeper_mac_desktop import display


class Clock:
    def __init__(self): self.now = 0.0
    def __call__(self): return self.now


class Readings:
    """The display's power, one reading per call, the last one repeated."""
    def __init__(self, *states): self.states, self.reads = list(states), 0
    def __call__(self):
        self.reads += 1
        return {"state": self.states.pop(0) if len(self.states) > 1 else self.states[0]}


class WatchTests(unittest.TestCase):
    def watch(self, *states, **options):
        self.clock, self.said, self.woken = Clock(), [], []
        self.readings = Readings(*states)
        return display.Watch(read=self.readings, wake=lambda: self.woken.append(self.clock.now), now=self.clock,
                             clock=lambda _format: f"t{self.clock.now:g}", say=self.said.append, **options)

    def run_for(self, watch, seconds, step=10):
        stop = None
        for _ in range(0, seconds, step):
            self.clock.now += step
            stop = watch() or stop
        return stop

    def test_an_awake_display_is_not_noted(self):
        watch = self.watch("on")
        self.assertIsNone(self.run_for(watch, 300))
        receipt = {}
        watch.finish(receipt)
        self.assertEqual((receipt, self.said, self.woken), ({}, [], []))

    def test_a_display_that_goes_off_is_woken_and_its_return_recorded(self):
        watch = self.watch("on", "off", "off", "on")
        self.assertIsNone(self.run_for(watch, 60))
        self.assertEqual(self.woken, [20.0])
        receipt = {}
        watch.finish(receipt)
        self.assertEqual(receipt["displayOff"], [{"off": "t20", "wakes": 1, "on": "t40"}])
        self.assertIn("display went off at t20", self.said[0])
        self.assertIn("display came back on at t40", self.said[1])
        self.assertEqual(self.said[-1], "display: off at t20, back on at t40")

    def test_a_display_that_stays_off_stops_the_lane_after_the_limit(self):
        watch = self.watch("off", give_up=120, wake_every=20)
        stop = self.run_for(watch, 300)
        self.assertIsInstance(stop, processes.DisplayAsleep)
        self.assertIsInstance(stop, processes.TimedOut)
        self.assertEqual(self.clock.now, 300)
        self.assertEqual(self.woken, [10.0, 30.0, 50.0, 70.0, 90.0, 110.0])
        reads = self.readings.reads
        self.run_for(watch, 60)
        self.assertEqual(self.readings.reads, reads)  # Once stopped it reads no more.
        receipt = {}
        watch.finish(receipt)
        self.assertTrue(receipt["displayOff"][0]["stopped"])
        self.assertIn("stopped the lane while off", self.said[-1])

    def test_an_unreadable_display_lets_the_command_continue(self):
        watch = self.watch("unknown")
        self.assertIsNone(self.run_for(watch, 600))
        self.assertEqual(self.woken, [])

    def test_an_unknown_reading_says_its_reason_once_and_stops_nothing(self):
        clock, said = Clock(), []
        reading = {"state": "unknown", "reason": "no one is logged in at the console"}
        watch = display.Watch(read=lambda: reading, wake=lambda: self.fail("woken"), now=clock,
                              clock=lambda _format: "t", say=said.append)
        for _ in range(40):
            clock.now += 10
            self.assertIsNone(watch())
        self.assertEqual(said, ["display: no one is logged in at the console; the lane goes on unwatched while it stays so"])
        self.assertEqual(watch.events, [])

    def test_a_display_still_off_at_the_end_is_said_so(self):
        watch = self.watch("on", "off")
        self.run_for(watch, 30)
        receipt = {}
        watch.finish(receipt)
        watch.finish(receipt)
        self.assertEqual(sum(line.startswith("display:") for line in self.said), 1)
        self.assertIn("still off when the lane ended", self.said[-1])

    def test_reads_are_spaced_by_the_poll(self):
        watch = self.watch("on", poll=30)
        self.run_for(watch, 100, step=1)
        self.assertEqual(self.readings.reads, 4)


class PowerTests(unittest.TestCase):
    def test_an_asleep_display_is_off_and_an_awake_one_on(self):
        with patch.dict(os.environ, {display.RECORDING: ""}):
            self.assertEqual(display.power(read=lambda: True), {"state": "off"})
            self.assertEqual(display.power(read=lambda: False), {"state": "on"})

    def test_a_failure_to_reach_coregraphics_is_unknown(self):
        def fail(): raise OSError("no WindowServer")
        with patch.dict(os.environ, {display.RECORDING: ""}):
            found = display.power(read=fail)
        self.assertEqual(found["state"], "unknown")
        self.assertIn("no WindowServer", found["reason"])

    def test_an_unloadable_coregraphics_is_unknown(self):
        with patch.dict(os.environ, {display.RECORDING: ""}), patch.object(display.ctypes.util, "find_library",
                                                                          return_value=None):
            self.assertEqual(display.power()["state"], "unknown")

    def test_an_asleep_reading_with_no_one_at_the_console_is_unknown(self):
        # build-host, 2026-12-18 08:34: at the login window CoreGraphics read asleep for a display powerd held on, and
        # the watch stopped a gate's suite as off for 198 s (vocaro/queuekeeper#551).
        with patch.dict(os.environ, {display.RECORDING: ""}):
            for user in ("root", None):
                found = display.power(read=lambda: True, console=lambda: user)
                self.assertEqual(found["state"], "unknown", user)
                self.assertIn("no one is logged in at the console", found["reason"])
            self.assertEqual(display.power(read=lambda: True, console=lambda: "someone"), {"state": "off"})
            # An awake reading needs no console user.
            def never(): raise AssertionError("the console was read")
            self.assertEqual(display.power(read=lambda: False, console=never), {"state": "on"})

    def test_the_recording_replaces_coregraphics(self):
        def never(): raise AssertionError("CoreGraphics was read")
        for value, state in (("asleep", "off"), ("awake", "on"), ("bogus", "unknown")):
            with patch.dict(os.environ, {display.RECORDING: value}):
                self.assertEqual(display.power(read=never)["state"], state)


class CoreTests(unittest.TestCase):
    def test_only_a_display_lane_has_the_watch(self):
        display.register()
        receipt = {}
        self.assertEqual(plugins.lane_watches([{"command": ["x"]}], receipt), [])
        found = plugins.lane_watches([{"command": ["x"]}, {"command": ["y"], "display": True}], receipt)
        self.assertEqual(len(found), 1)
        self.assertIsInstance(found[0], display.Watch)

    def test_watches_stop_on_the_first_reason(self):
        reason = processes.DisplayAsleep("off")
        self.assertIs(cli.Watches([lambda: None, lambda: reason, lambda: processes.Canceled("x")])(), reason)
        self.assertIsNone(cli.Watches([lambda: None])())


if __name__ == "__main__":
    unittest.main()

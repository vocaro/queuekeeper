"""The last safe start for a lane using a reserved device."""
import contextlib
from datetime import datetime, timedelta
from io import StringIO
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch
import uuid

import host_isolation  # noqa: F401 -- protect host services before test imports
from test_support import mobile_host  # noqa: F401 -- registers Mobile and Mac desktop
from queuekeeper import cli, config, resources
from queuekeeper_mac_desktop import reservations
from queuekeeper_mobile import devices
from test_support.admission import LaneCase


class DeviceWindowWaitTests(LaneCase):
    """A device lane waits for admission only until the last start that can finish within the window the session
    holds the device for, so that a window is not spent queued."""

    def lane(self, name="device", **options):
        """Beta with the lane name and its marker, in a device record of this test's, the session being session-a."""
        environment = patch.dict(os.environ, {devices.OVERRIDE: str(Path(self.temp.name) / "device-handoff.json"),
                                              devices.OWNER: "session-a"})
        environment.start()
        self.addCleanup(environment.stop)
        ran = self.marker(Path("Beta"), name, "ran")
        return self.project("Beta", **{name: {"command": [sys.executable, "-c", f"open({str(ran)!r}, 'w')"],
                                              "resource": "heavy", "here": "a physical device", "timeout": 120,
                                              **options}}), ran

    def reserve(self, seconds, owner="session-a", key="iPhone"):
        until = (datetime.now().astimezone() + timedelta(seconds=seconds)).isoformat()
        devices.Record().reserve(key, owner=owner, revision=0, purpose="the owner's window", release_by=until)

    def measure(self, label, *seconds, outcome="released", keys=None):
        for held in seconds:
            event = {"event": "ended"} if keys is None else {"event": "device-lane-passed", "devices": keys}
            resources.append_log({**event, "identity": str(uuid.uuid4()), "pid": 1, "kind": "heavy",
                                  "label": label[:resources.LABEL_LIMIT], "outcome": outcome, "slots": [0],
                                  "held": held})

    def test_a_window_that_runs_out_during_the_wait_ends_it_busy_with_nothing_run(self):
        """The wait ends at the last start and not at the default admission timeout, which here would take an hour."""
        root, ran = self.lane(devices=["iPhone"])
        self.reserve(3600)
        self.hold(0, 1, 2)
        with patch.object(devices.WindowWait, "left", return_value=0.05):
            status, error = self.run_lane(root, "device")
        self.assertEqual(status, resources.BUSY, error)
        self.assertIn("queuekeeper: device not run on this Mac", error)
        self.assertIn("queuekeeper: device stopped waiting: the window on iPhone ends ", error)
        self.assertIn("No device result was recorded", error)
        self.assertFalse(ran.exists())
        self.assertFalse((root / ".build/queuekeeper/device/source.json").exists())

    def test_if_free_caps_its_direct_probe_at_the_last_start_in_the_device_window(self):
        root, ran = self.lane(devices=["iPhone"])
        self.measure("Beta device", 60, keys=["iPhone"])
        for remaining in (None, 2.5):
            with self.subTest(remaining=remaining):
                now = datetime.now().astimezone()
                if remaining is not None:
                    self.reserve(devices.TERMINATION + devices.RESTORATION + 60 + remaining)
                    # Align the fake clock exactly with the deadline the fixture wrote.
                    window = devices.held_window(["iPhone"], "session-a")
                    now = devices.WindowWait(window, 60).latest - timedelta(seconds=remaining)
                began = now

                def busy(label, *, timeout, **options):
                    nonlocal now
                    now += timedelta(seconds=timeout)
                    raise TimeoutError("Resource queue busy")

                with patch.object(devices, "datetime", wraps=datetime) as clock, patch.object(reservations, "datetime", clock), \
                        patch.object(resources, "Admission", side_effect=busy) as admission, \
                        patch.object(cli, "refresh_policy", return_value="policy"), \
                        patch.object(cli, "source_identity", return_value={}), \
                        contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()) as error:
                    clock.now.side_effect = lambda zone: now.astimezone(zone)
                    started = time.monotonic()
                    status = cli.main(["--project", str(root), "run", "--if-free", "device"])
                    spent = time.monotonic() - started
                said = error.getvalue()
                self.assertEqual(status, resources.BUSY, said)
                admission.assert_called_once()
                # The probe waits the cap, less at most the real time the run took before it, which a wait that counts
                # down on time.monotonic loses, and timedelta's rounding to a microsecond: on a loaded Mac an exact
                # comparison failed with 4.999999 != 5 (vocaro/queuekeeper#258).
                cap, probed = cli.FREE_WAIT if remaining is None else remaining, (now - began).total_seconds()
                self.assertLessEqual(probed, cap)
                self.assertGreaterEqual(probed, cap - spent - 1e-6)
                self.assertRegex(said, r"queuekeeper: device not run on this Mac .*: Resource queue busy")
                self.assertEqual("queuekeeper: device stopped waiting: the window on iPhone ends " in said, remaining is not None)
                self.assertEqual("No device result was recorded" in said, remaining is not None)
                self.assertFalse(ran.exists())
                self.assertFalse((root / ".build/queuekeeper/device/source.json").exists())

    def test_a_default_timeout_inside_a_window_with_time_left_blames_no_window(self):
        root, ran = self.lane(devices=["iPhone"])
        self.reserve(3600)
        self.hold(0, 1, 2)
        with patch.object(cli.remote, "OVERFLOW_TIMEOUT", 0.05):
            status, error = self.run_lane(root, "device")
        self.assertEqual(status, resources.BUSY, error)
        self.assertIn("queuekeeper: device not run on this Mac", error)
        self.assertIn("Resource queue busy", error)
        self.assertNotIn("stopped waiting", error)
        self.assertFalse(ran.exists())

    def test_a_window_with_time_left_runs_the_lane_and_reports_what_is_left(self):
        root, ran = self.lane(devices=["iPhone"])
        self.reserve(3600)
        self.measure("Beta device", 7000)  # An old release entry does not establish a pass.
        status, error = self.run_lane(root, "device")
        self.assertEqual(status, 0, error)
        self.assertTrue(ran.exists())
        self.assertIn("queuekeeper: device waits for admission at most until ", error)
        self.assertIn("its full-pass budget of 120s", error)
        self.assertRegex(error, r"devices: iPhone after [\d.]+s waiting for admission: \d+s left in the reservation")

    def test_a_start_that_cannot_finish_is_not_made_even_on_a_free_host(self):
        root, ran = self.lane(devices=["iPhone"])
        self.reserve(3600)
        self.measure("Beta device", 7000, 7200, 6800, keys=["iPhone"])
        status, error = self.run_lane(root, "device")
        self.assertEqual(status, resources.BUSY, error)
        self.assertRegex(error, r"queuekeeper: device not run on this Mac.*: the window on iPhone ends ")
        self.assertIn("its measured 7000s", error)
        self.assertNotIn("stopped waiting", error)
        self.assertFalse(ran.exists())
        # A run with arguments is not the run those measured, and fits.
        status, error = self.run_lane(root, "device", "--", "one test")
        self.assertEqual(status, 0, error)
        self.assertTrue(ran.exists())

    def test_a_measured_run_that_fits_starts(self):
        root, ran = self.lane(devices=["iPhone"])
        self.reserve(3600)
        self.measure("Beta device", 600, keys=["iPhone"])
        status, error = self.run_lane(root, "device")
        self.assertEqual(status, 0, error)
        self.assertIn("its measured 600s", error)
        self.assertTrue(ran.exists())

    def test_a_lane_that_names_no_device_is_not_bound_by_a_window_the_session_holds(self):
        """Negative control: a measured time that would refuse a device lane, on a lane that does not use the device."""
        root, ran = self.lane(name="gate")
        self.reserve(3600)
        self.measure("Beta gate", 7000)
        status, error = self.run_lane(root, "gate")
        self.assertEqual(status, 0, error)
        self.assertTrue(ran.exists())
        self.assertNotIn("window", error)
        self.assertNotIn("waits for admission", error)

    def test_a_device_another_session_holds_gives_this_session_no_window(self):
        root, ran = self.lane(devices=["iPhone"])
        self.reserve(3600, owner="session-b")
        self.measure("Beta device", 7000)
        status, error = self.run_lane(root, "device")
        self.assertEqual(status, 0, error)
        self.assertTrue(ran.exists())
        self.assertNotIn("waits for admission", error)

    def test_the_earliest_of_the_lanes_devices_is_its_window(self):
        self.lane()
        self.reserve(3600)
        self.reserve(1800, key="iPad")
        self.reserve(60, key="Other")
        window = devices.held_window(["iPhone", "iPad"], "session-a")
        self.assertEqual(sorted(window["devices"]), ["iPad", "iPhone"])
        self.assertLess(devices.moment(window["until"]), datetime.now().astimezone() + timedelta(seconds=1801))
        self.assertGreater(devices.moment(window["until"]), datetime.now().astimezone() + timedelta(seconds=1000))
        self.assertIsNone(devices.held_window(["iPhone"], "session-b"))
        self.assertIsNone(devices.held_window([], "session-a"))

    def test_the_wait_is_the_time_left_before_the_run_and_its_cleanup(self):
        until = (datetime.now().astimezone() + timedelta(seconds=3600)).isoformat()
        waiting = devices.WindowWait({"devices": ["iPhone"], "until": until, "cleanupSeconds": 100}, 500)
        self.assertAlmostEqual(waiting.seconds(5400), 3000, delta=120)
        self.assertTrue(waiting.limited)
        # The shorter default timeout stands, and then the window cut nothing short.
        waiting = devices.WindowWait({"devices": ["iPhone"], "until": until, "cleanupSeconds": 100}, 500)
        self.assertEqual(waiting.seconds(60), 60)
        self.assertFalse(waiting.limited)
        # No measurement leaves the shortest bounded run.
        waiting = devices.WindowWait({"devices": ["iPhone"], "until": until, "cleanupSeconds": 100})
        self.assertAlmostEqual(waiting.seconds(5400), 3600 - 100 - devices.MINIMUM, delta=120)

    def test_work_a_lease_sent_is_bound_by_the_leases_window(self):
        """The window comes from the Mac that sent the work, on a lane that names no device; a window past its last
        start leaves work no run has measured no time to wait."""
        root, ran = self.lane(name="gate")
        over = (datetime.now().astimezone() + timedelta(seconds=1)).isoformat()
        window = json.dumps({"devices": {"iPhone": "UDID"}, "until": over, "cleanupSeconds": 100, "budgetSeconds": None})
        command = [sys.executable, "-c", f"open({str(ran)!r}, 'w')"]
        self.hold(0, 1, 2)
        with patch.dict(os.environ, {devices.WINDOW: window}):
            status, error = self.run_lane(root, "gate")
        self.assertEqual(status, resources.BUSY, error)
        self.assertIn("queuekeeper: gate stopped waiting: the window on iPhone ends ", error)
        self.assertFalse(ran.exists())
        with patch.dict(os.environ, {devices.WINDOW: window}), patch.object(cli, "refresh_policy", return_value="p"), \
                patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stderr(StringIO()) as said:
            status = cli.main(["--project", str(root), "admit", "--here", "--", *command])
        self.assertEqual(status, resources.BUSY, said.getvalue())
        self.assertIn("queuekeeper: the command stopped waiting: the window on iPhone ends ", said.getvalue())
        self.assertFalse(ran.exists())
        # Its label's measured time refuses the same command before any wait.
        self.measure(" ".join(command), 60)
        with patch.dict(os.environ, {devices.WINDOW: window}), patch.object(cli, "refresh_policy", return_value="p"), \
                patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stderr(StringIO()) as said:
            status = cli.main(["--project", str(root), "admit", "--here", "--", *command])
        self.assertEqual(status, resources.BUSY, said.getvalue())
        self.assertRegex(said.getvalue(), r"queuekeeper: the command not run on this Mac.*: the window on iPhone ends ")
        self.assertFalse(ran.exists())

    def test_only_a_filtered_device_lane_leaves_an_unestimated_run_to_its_reservation_bound(self):
        root, ran = self.lane(devices=["iPhone"])
        self.reserve(1)
        status, error = self.run_lane(root, "device")
        self.assertEqual(status, resources.BUSY, error)
        self.assertFalse(ran.exists())
        status, error = self.run_lane(root, "device", "--", "filter")
        self.assertEqual(status, 0, error)
        self.assertTrue(ran.exists())

    def test_a_full_pass_budget_and_cleanup_must_fit_even_with_a_shorter_passing_sample(self):
        keys = ["iPad", "iPhone"]
        root, ran = self.lane(devices=keys, deviceRunMinutes=90)
        self.reserve(5500)  # 5400 seconds for the run fits, but the additional 165 seconds do not.
        self.measure("Beta device", 5300, keys=keys)
        self.measure("Beta device", 36000, keys=["iPhone"])
        status, error = self.run_lane(root, "device")
        self.assertEqual(status, resources.BUSY, error)
        self.assertIn("its full-pass budget of 5400s", error)
        self.assertIn("165s kept for cleanup", error)
        self.assertFalse(ran.exists())
        self.assertFalse((root / ".build/queuekeeper/device/results/device-pass.json").exists())

    def test_a_longer_passing_sample_overrides_the_configured_budget(self):
        keys = ["iPad", "iPhone"]
        root, ran = self.lane(devices=keys, deviceRunMinutes=90)
        self.reserve(5900)
        self.measure("Beta device", 6000, keys=keys)
        status, error = self.run_lane(root, "device")
        self.assertEqual(status, resources.BUSY, error)
        self.assertIn("its measured 6000s", error)
        self.assertFalse(ran.exists())

    def test_a_cutoff_crossed_during_preparation_or_provisioning_refuses_the_start(self):
        root, ran = self.lane(devices=["iPad", "iPhone"], deviceRunMinutes=90)
        self.reserve(7200)
        window = devices.held_window(["iPhone"], "session-a")
        latest = devices.WindowWait(window, budget=5400).latest
        for step in ("reap_here", "provisioned_here"):
            with self.subTest(step=step):
                now = latest - timedelta(seconds=60)

                def prepare(*_args):
                    nonlocal now
                    now = latest + timedelta(seconds=1)

                with patch.object(devices, "datetime", wraps=datetime) as clock, \
                        patch.object(reservations, "datetime", clock), patch.object(cli, step, side_effect=prepare) as run:
                    clock.now.side_effect = lambda zone: now.astimezone(zone)
                    status, error = self.run_lane(root, "device")
                run.assert_called_once()
                self.assertEqual(status, resources.BUSY, error)
                self.assertIn("No device result was recorded", error)
                self.assertFalse(ran.exists())

    def test_only_a_judged_whole_pass_on_both_devices_records_a_sample(self):
        keys = ["iPad", "iPhone"]
        command = """import json, os, sys
from pathlib import Path
keys = ["iPad"] if os.environ.get("PARTIAL") else ["iPad", "iPhone"]
parts = [{"key": key, "outcome": "passed"} for key in keys]
(Path(os.environ["QUEUEKEEPER_RESULTS_DIR"]) / "device-pass.json").write_text(json.dumps({"status": 0, "devices": parts}))
print("Ran " + os.environ.get("TEST_COUNT", "12") + " tests")
sys.exit(int(os.environ.get("EXIT", "0")))
"""
        root, _ = self.lane(devices=keys, minimumTests=12, command=[sys.executable, "-c", command])
        for variables, args, expected in [({}, ["--", "filter"], 0), ({}, ["--expect", "12"], 0),
                                           ({"PARTIAL": "1"}, [], 0), ({"TEST_COUNT": "6"}, [], 2),
                                           ({"EXIT": "3"}, [], 3), ({"EXIT": "1"}, [], 1)]:
            with self.subTest(variables=variables, args=args), patch.dict(os.environ, variables):
                status, error = self.run_lane(root, "device", *args)
                self.assertEqual(status, expected, error)
                self.assertIsNone(resources.measured_seconds("Beta device", devices=keys))
        status, error = self.run_lane(root, "device")
        self.assertEqual(status, 0, error)
        self.assertIsNotNone(resources.measured_seconds("Beta device", devices=keys))

    def test_measured_time_is_the_median_of_the_latest_runs_that_ended_on_their_own(self):
        self.assertIsNone(resources.measured_seconds("Beta device"))
        self.measure("Beta device", 9000, 100, 200, 300, 400, 500)
        self.measure("Beta device", 90000, outcome="timed-out")
        self.measure("Beta gate", 90000)
        self.assertEqual(resources.measured_seconds("Beta device"), 300)
        keys = ["iPad", "iPhone"]
        self.assertIsNone(resources.measured_seconds("Beta device", devices=keys))
        self.measure("Beta device", 9000, 100, 200, 300, 400, 500, keys=keys)
        self.measure("Beta device", 2, 2, 2)
        self.measure("Beta device", 2, 2, 2, keys=["iPad"])
        self.assertEqual(resources.measured_seconds("Beta device", devices=keys), 300)

    def test_a_lanes_devices_come_from_its_key_or_a_device_pass_up_to_its_own_arguments(self):
        words = ["python3", "scripts/qk", "devices", "pass", "--device", "iPad", "--device=iPhone", "--wait", "0", "--",
                 "run", "--device", "{udid}"]
        self.assertEqual(config.lane_devices({"command": words}), ["iPad", "iPhone"])
        self.assertEqual(config.lane_devices({"command": ["run.py"], "devices": ["iPhone"]}), ["iPhone"])
        self.assertEqual(config.lane_devices({"command": ["run.py", "--device", "x"]}), [])
        self.assertEqual(config.lane_devices({"parallel": ["a"]}), [])

    def test_a_lanes_devices_are_named_entries_of_an_admitted_lane(self):
        source = {"schemaVersion": 1, "name": "Beta", "lanes": {"device": {"command": ["run"], "devices": ["iPhone"]}}}
        self.assertEqual(config.parse(json.dumps(source))["lanes"]["device"]["devices"], ["iPhone"])
        for wrong in ([], "iPhone", [""], [1]):
            with self.subTest(wrong), self.assertRaisesRegex(ValueError, "device.devices must be a non-empty list"):
                source["lanes"]["device"]["devices"] = wrong
                config.parse(json.dumps(source))
        source["lanes"]["device"].update(devices=["iPhone"], resource="self")
        with self.assertRaisesRegex(ValueError, "device.devices needs an admitted lane"):
            config.parse(json.dumps(source))

    def test_a_device_budget_is_a_positive_integer_on_an_admitted_device_lane(self):
        lane = {"command": ["run"], "devices": ["iPad", "iPhone"], "deviceRunMinutes": 90}
        source = {"schemaVersion": 1, "name": "Beta", "lanes": {"device": lane}}
        self.assertEqual(config.parse(json.dumps(source))["lanes"]["device"]["deviceRunMinutes"], 90)
        for wrong in (0, -1, 1.5, True):
            with self.subTest(wrong), self.assertRaisesRegex(ValueError, "deviceRunMinutes must be a positive integer"):
                lane["deviceRunMinutes"] = wrong
                config.parse(json.dumps(source))
        lane["deviceRunMinutes"] = 90
        del lane["devices"]
        with self.assertRaisesRegex(ValueError, "deviceRunMinutes needs an admitted device lane"):
            config.parse(json.dumps(source))

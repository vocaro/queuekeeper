"""Foreground reservations and the admission wait for a lane that needs the screen."""
import contextlib
from datetime import datetime, timedelta
from io import StringIO
import json
import os
from pathlib import Path
import signal
import sys
from unittest.mock import patch

import host_isolation  # noqa: F401 -- protect host services before test imports
from test_support import desktop_host  # noqa: F401 -- registers Mac desktop
from queuekeeper import cli, processes, resources
from queuekeeper_mac_desktop import foreground, reservations
from queuekeeper_mobile import devices
from test_support import farm as farm_fixture
from test_support.admission import LaneCase

USES = ("queuekeeper_mobile",)  # The device record defers physical devices to another Mac.


class ForegroundAdmissionTests(LaneCase):
    def foreground_project(self):
        """Beta, whose gate lane takes the foreground, on another Mac whose device record is this test's and whose
        foreground reads ready, and the marker that lane leaves if it runs."""
        ran = self.marker(Path("Beta"), "gate", "ran")
        beta = self.project("Beta", gate={"command": [sys.executable, "-c", f"open({str(ran)!r}, 'w')"],
                                          "resource": "heavy", "foreground": True})
        environment = patch.dict(os.environ, {devices.OVERRIDE: str(Path(self.temp.name) / "device-handoff.json")})
        environment.start()
        self.addCleanup(environment.stop)
        ready = patch.object(foreground, "problems", return_value=[])
        ready.start()
        self.addCleanup(ready.stop)
        devices.Record().defer("Workstation-MacBook-Pro")
        farm_fixture.takes_foreground(self)
        return beta, ran

    def admit_foreground(self, root, command):
        """qk admit --foreground --here of command, waiting for nothing: its status and what it printed on stderr."""
        with patch.object(cli, "refresh_policy", return_value="policy"), \
                patch.object(cli, "source_identity", return_value={}), \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()) as error:
            return cli.main(["--project", str(root), "admit", "--foreground", "--here", "--timeout", "0", "--",
                             *command]), error.getvalue()

    def test_work_whose_wait_for_the_farm_macs_foreground_runs_out_is_busy_not_an_eng_error(self):
        """Its TimeoutError, an OSError, made qk run exit 2, which the queue takes for a failure (#297), as an
        admission wait's did (#268). Waiting for no time reaches it without foreground.POLL's sleep."""
        from queuekeeper import remote
        beta, ran = self.foreground_project()
        command = [sys.executable, "-c", f"open({str(ran)!r}, 'w')"]
        # Negative control: an OSError of queuekeeper's own, raised where the wait's is, is still queuekeeper's error, exit 2.
        with patch.object(foreground, "slot", side_effect=OSError("the disk went away")):
            for status, error in [self.run_lane(beta, "--here", "gate"), self.admit_foreground(beta, command)]:
                self.assertEqual(status, 2, error)
                self.assertIn("queuekeeper: the disk went away", error)
                self.assertNotIn("not run on", error)
        record = devices.Record()
        release_by = (datetime.now().astimezone() + timedelta(hours=1)).isoformat()
        held = record.reserve(devices.FOREGROUND, owner="another run", revision=0, purpose="its tests",
                              release_by=release_by)
        with patch.object(remote, "OVERFLOW_TIMEOUT", 0):
            status, error = self.run_lane(beta, "--here", "gate")
        self.assertEqual(status, resources.BUSY, error)
        self.assertIn("queuekeeper: gate not run on this Mac", error)
        self.assertIn("foreground stayed held by another run for 0s", error)
        status, error = self.admit_foreground(beta, command)
        self.assertEqual(status, resources.BUSY, error)
        self.assertIn("queuekeeper: the command not run on this Mac", error)
        self.assertIn("foreground stayed held by another run for 0s", error)
        self.assertFalse(ran.exists())
        # The wait took nothing from the run that holds it.
        self.assertEqual(record.entry(devices.FOREGROUND)["revision"], held["revision"])

    def test_canceling_a_foreground_lane_while_waiting_for_admission_leaves_no_lease(self):
        beta, ran = self.foreground_project()
        self.hold(0, 1, 2)
        record = devices.Record()
        observed, guarded = [], []
        observe = resources.Admission._observe

        @contextlib.contextmanager
        def guard(owner, **options):
            guarded.append(owner)
            yield

        def cancel_after_observing(admission):
            observe(admission)
            waiter = json.loads(admission.wait_record.read_text())
            self.assertIsNone(record.entry(devices.FOREGROUND))
            head, = foreground.reservations.waiting(record.load(), devices.FOREGROUND)
            self.assertEqual((waiter["pid"], waiter["start"]), (head["pid"], head["start"]))
            self.assertFalse(admission.descriptors)
            self.assertFalse(ran.exists())
            observed.append(admission.wait_record)

        # Deliver the synthetic stop at the first published host wait, without using a real signal or the desktop.
        with patch.object(foreground, "GUARDS", [guard]), patch.object(foreground, "front", return_value="Finder"), \
                patch.object(foreground.opened_apps, "read", return_value=[]), \
                patch.object(foreground.opened_apps, "settle", return_value=None), \
                patch.object(resources.Admission, "_observe", cancel_after_observing), \
                patch.object(processes, "requested", side_effect=lambda: signal.SIGTERM if observed else None):
            with self.assertRaisesRegex(processes.Interrupted, "SIGTERM while waiting for admission"):
                self.run_lane(beta, "--here", "gate")

        [wait_record] = observed
        self.assertEqual(guarded, [])
        self.assertIsNone(record.entry(devices.FOREGROUND))
        self.assertEqual(foreground.reservations.waiting(record.load(), devices.FOREGROUND), [])
        self.assertFalse(wait_record.exists())
        self.assertFalse((resources.slot_directory() / resources.QUEUE).exists())
        self.assertFalse(ran.exists())
        self.assertEqual([(line["event"], line["outcome"]) for line in self.lines()], [("withdrawn", "stopped")])

    def test_a_foreground_release_that_times_out_after_the_lane_ran_is_not_reported_as_not_run(self):
        """Only the wait to enter is BUSY: the same TimeoutError once the lane has run must not say it did not."""
        beta, ran = self.foreground_project()
        failure = TimeoutError("the device record stayed locked for 30s; nothing was changed")
        with patch.object(foreground.reservations.Record, "release", side_effect=failure), \
                patch.object(foreground, "GUARDS", []), patch.object(foreground, "front", return_value="Finder"), \
                patch.object(foreground.opened_apps, "read", return_value=[]), \
                patch.object(foreground.opened_apps, "settle", return_value=None), \
                patch.object(cli.plugins.FOREGROUND, "guarded_alerts", return_value=None), \
                patch.object(cli.plugins.FOREGROUND, "cleared_notifications", return_value=None):
            status, error = self.run_lane(beta, "--here", "gate")
        self.assertEqual(status, 2, error)
        self.assertTrue(ran.exists())
        self.assertIn("stayed locked", error)
        self.assertNotIn("not run on", error)
        # The screen release failed after work ended. The host's heavy capacity is still free.
        with resources.Admission("next gate", whole_host=True, timeout=0): pass


class ForegroundWindowWaitTests(LaneCase):
    """A foreground lane run here under the session's mac-foreground reservation waits for admission only until the
    last start that can finish before the reservation's expected release, as a device lane does in its device's
    window (vocaro/queuekeeper#362). No screen is taken: what a run past admission would clear is stubbed to end it
    there with ADMITTED."""
    ADMITTED = 77

    def lane(self):
        """Beta with a foreground lane, screen, on this Mac, a workstation, in a device record of this test's, the
        session being session-a."""
        from queuekeeper import plugins
        environment = patch.dict(os.environ, {devices.OVERRIDE: str(Path(self.temp.name) / "device-handoff.json"),
                                              devices.OWNER: "session-a"})
        environment.start()
        self.addCleanup(environment.stop)
        for patcher in (patch.object(reservations, "takes_foreground", return_value=False),
                        patch.object(plugins.FOREGROUND, "guarded_alerts", return_value=self.ADMITTED)):
            patcher.start()
            self.addCleanup(patcher.stop)
        ran = self.marker(Path("Beta"), "screen", "ran")
        return self.project("Beta", screen={"command": [sys.executable, "-c", f"open({str(ran)!r}, 'w')"],
                                            "resource": "heavy", "foreground": True, "timeout": 120}), ran

    def reserve(self, seconds, owner="session-a"):
        until = (datetime.now().astimezone() + timedelta(seconds=seconds)).isoformat()
        devices.Record().reserve(devices.FOREGROUND, owner=owner, revision=0, purpose="the owner's window",
                                 release_by=until)

    def test_a_window_that_runs_out_during_the_wait_ends_it_busy_with_nothing_run(self):
        root, ran = self.lane()
        self.reserve(3600)
        self.hold(0, 1, 2)
        with patch.object(reservations.WindowWait, "left", return_value=0.05):
            status, error = self.run_lane(root, "--here", "screen")
        self.assertEqual(status, resources.BUSY, error)
        self.assertIn("queuekeeper: screen not run on this Mac", error)
        self.assertIn("queuekeeper: screen stopped waiting: the window on mac-foreground ends ", error)
        self.assertIn("Nothing ran", error)
        self.assertNotIn("device result", error)
        self.assertFalse(ran.exists())

    def test_a_measured_run_that_fits_is_admitted_after_saying_its_last_start(self):
        root, ran = self.lane()
        self.reserve(3600)
        self.measure("Beta screen", 600)
        status, error = self.run_lane(root, "--here", "screen")
        self.assertEqual(status, self.ADMITTED, error)
        self.assertIn("queuekeeper: screen waits for admission at most until ", error)
        self.assertIn("the window on mac-foreground ends ", error)
        self.assertIn("its measured 600s", error)

    def test_a_whole_run_with_no_measurement_needs_the_timeout_its_lane_sets_to_fit(self):
        """A lane that sets none is unestimated, and fits a 30-minute window, as tests/apple/test_devices.py's
        foreground lane does."""
        root, ran = self.lane()
        self.reserve(3600)
        status, error = self.run_lane(root, "--here", "screen")
        self.assertEqual(status, self.ADMITTED, error)
        self.assertIn("its full-pass budget of 120s", error)

    def test_a_start_that_cannot_finish_is_not_made_even_on_a_free_host(self):
        root, ran = self.lane()
        self.reserve(3600)
        self.measure("Beta screen", 7000, 7200, 6800)
        status, error = self.run_lane(root, "--here", "screen")
        self.assertEqual(status, resources.BUSY, error)
        self.assertRegex(error, r"queuekeeper: screen not run on this Mac.*: the window on mac-foreground ends ")
        self.assertIn("its measured 7000s", error)
        self.assertIn("Nothing ran", error)
        self.assertNotIn("stopped waiting", error)
        self.assertFalse(ran.exists())
        # A run with arguments is not the run those measured, and fits.
        status, error = self.run_lane(root, "--here", "screen", "--", "one test")
        self.assertEqual(status, self.ADMITTED, error)
        self.assertIn("no measured run of it, so the shortest bounded run", error)

    def test_an_unmeasured_run_past_the_last_start_is_refused_too(self):
        """No bounded run enforces the foreground's window, as the device runner does a device's, so a run with
        arguments is refused once even the shortest run and its cleanup no longer fit."""
        root, ran = self.lane()
        self.reserve(reservations.TERMINATION + reservations.RESTORATION + reservations.MINIMUM - 5)
        status, error = self.run_lane(root, "--here", "screen", "--", "one test")
        self.assertEqual(status, resources.BUSY, error)
        self.assertRegex(error, r"queuekeeper: screen not run on this Mac.*: the window on mac-foreground ends ")
        self.assertFalse(ran.exists())

    def test_foreground_work_admitted_here_is_bound_the_same_way(self):
        root, ran = self.lane()
        self.reserve(reservations.TERMINATION + reservations.RESTORATION + reservations.MINIMUM - 5)
        command = [sys.executable, "-c", f"open({str(ran)!r}, 'w')"]
        with patch.object(cli, "refresh_policy", return_value="policy"), \
                patch.object(cli, "source_identity", return_value={}), \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()) as said:
            status = cli.main(["--project", str(root), "admit", "--foreground", "--here", "--", *command])
        self.assertEqual(status, resources.BUSY, said.getvalue())
        self.assertRegex(said.getvalue(), r"queuekeeper: the command not run on this Mac.*: the window on mac-foreground "
                                          r"ends .*\. Nothing ran")
        self.assertFalse(ran.exists())

    def test_a_lane_that_takes_no_foreground_is_not_bound_by_the_foreground_window(self):
        """Negative control: a measured time that would refuse the foreground lane, on a lane that takes no screen."""
        root, ran = self.lane()
        gate = self.project("Gamma", gate={"command": [sys.executable, "-c", "pass"], "resource": "heavy",
                                           "timeout": 120})
        self.reserve(3600)
        self.measure("Gamma gate", 7000)
        status, error = self.run_lane(gate, "--here", "gate")
        self.assertEqual(status, 0, error)
        self.assertNotIn("window", error)
        self.assertNotIn("waits for admission", error)

    def test_the_window_is_the_sessions_reservation_with_an_expected_release_on_a_workstation(self):
        self.lane()
        self.reserve(1800)
        window = reservations.foreground_window("session-a")
        self.assertEqual(window["devices"], [reservations.FOREGROUND])
        self.assertEqual(window["cleanupSeconds"], reservations.TERMINATION + reservations.RESTORATION)
        self.assertGreater(reservations.moment(window["until"]), datetime.now().astimezone() + timedelta(seconds=1000))
        self.assertIsNone(reservations.foreground_window("session-b"))
        self.assertIsNone(reservations.foreground_window(None))
        # A Mac that takes foreground work by itself holds the entry for each run, which may outlast its release.
        with patch.object(reservations, "takes_foreground", return_value=True):
            self.assertIsNone(reservations.foreground_window("session-a"))
        # An entry without an expected release bounds nothing.
        value = devices.Record().load()
        value["devices"][reservations.FOREGROUND].pop("expectedReleaseBy")
        record = type("Record", (), {"load": lambda self: value})()
        self.assertIsNone(reservations.foreground_window("session-a", record))

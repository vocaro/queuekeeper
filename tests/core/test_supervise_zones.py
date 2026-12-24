"""The Mac's time zone changing while supervise, or a bounded wait, watches a command (vocaro/queuekeeper#667): the
kernel prints every start anew, and the command and what it started are still its own.

The zone changes in this process's TZ, which its own reading of the kernel follows, and every process it starts from
then on; this Mac's zone is left alone."""
import contextlib
from io import StringIO
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import host_isolation
from host_isolation import stretched
from test_support.zones import EAST, WEST, zone

from queuekeeper import processes, progress, resources

# Starts a sleeper in a session of its own, which only its parent links to the command, says where, and then does
# what its second argument says.
ROOT = """import os, subprocess, sys, time
sleeper = subprocess.Popen([sys.executable, "-c", "import signal, sys, time; {ignore}open(sys.argv[1], 'w').close(); "
                                                  "time.sleep(900)", sys.argv[1] + ".ready"],
                           start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
while not os.path.exists(sys.argv[1] + ".ready"): time.sleep(0.01)
with open(sys.argv[1] + ".part", "w") as told: told.write(str(sleeper.pid))
os.replace(sys.argv[1] + ".part", sys.argv[1])
while not os.path.exists(sys.argv[1] + ".changed"): time.sleep(0.05)
time.sleep(float(sys.argv[2]))
"""
IGNORE_TERM = "signal.signal(signal.SIGTERM, signal.SIG_IGN); "


def running(pid):
    found = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(found) and not found.startswith("Z")


class Changing(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.here = Path(temp.name).resolve()
        self.told = self.here / "sleeper"
        self.looks = 0
        west = zone(WEST)
        west.__enter__()
        self.addCleanup(west.__exit__, None, None, None)

    def command(self, after, ignore=""):
        """The command above, which runs after seconds more once the zone has changed."""
        sleeper = lambda: self.told.exists() and running(int(self.told.read_text()))
        self.addCleanup(lambda: sleeper() and os.kill(int(self.told.read_text()), signal.SIGKILL))
        return [sys.executable, "-c", ROOT.replace("{ignore}", ignore), str(self.told), str(after)]

    def change(self):
        os.environ["TZ"] = EAST
        time.tzset()
        Path(f"{self.told}.changed").touch()

    def change_once_seen(self):
        """supervise's stop_when, which it asks after each sample: change the zone once two samples have been taken
        since the sleeper began, and stop nothing."""
        if self.told.exists() and os.environ["TZ"] == WEST:
            self.looks += 1
            if self.looks == 3: self.change()

    def supervise(self, command, **options):
        said = StringIO()
        with contextlib.redirect_stderr(said):
            try: return processes.supervise(command, cwd=self.here, stop_when=self.change_once_seen,
                                            stdout=subprocess.DEVNULL, kill_after=1, **options), said.getvalue()
            except processes.TimedOut as error: return error, said.getvalue()
            except (processes.Interrupted, processes.Unconfirmed) as error: return error, said.getvalue()
            finally: self.assertEqual(os.environ["TZ"], EAST, "the zone did not change while it ran")

    def assert_sleeper_ended(self):
        self.assertFalse(running(int(self.told.read_text())), "the sleeper the command started still runs")


class Supervision(Changing):
    def test_a_timeout_after_the_change_stops_the_command_and_what_it_started(self):
        outcome, _said = self.supervise(self.command(900), timeout=stretched(4))
        self.assertIs(type(outcome), processes.TimedOut, outcome)
        self.assert_sleeper_ended()

    def test_a_stop_signal_after_the_change_reaches_what_the_command_started(self):
        self.addCleanup(processes._arrivals.clear)
        self.addCleanup(processes._stops.clear)
        change = self.change_once_seen

        def change_and_stop():
            before = os.environ["TZ"]
            change()
            if os.environ["TZ"] != before: processes.request_stop(signal.SIGTERM)
        self.change_once_seen = change_and_stop
        outcome, _said = self.supervise(self.command(900), timeout=stretched(30))
        self.assertIs(type(outcome), processes.Interrupted, outcome)
        self.assert_sleeper_ended()

    def test_a_passing_command_leaves_nothing_it_started_behind(self):
        with patch.object(processes, "LINGER", 0.5):
            outcome, _said = self.supervise(self.command(1), timeout=stretched(30))
        self.assertEqual(outcome, 0)
        self.assert_sleeper_ended()

    def test_a_hung_command_is_still_found_stalled(self):
        monitor = progress.Monitor({"seconds": 2, "action": "stop", "reason": "fixture"}, self.here / "run.log", None)
        (self.here / "run.log").touch()
        outcome, _said = self.supervise(self.command(900), timeout=stretched(60), progress=monitor)
        self.assertIs(type(outcome), processes.Stalled, outcome)
        self.assert_sleeper_ended()
        self.assertEqual(monitor.cpu_gone["reused"], 0, monitor.cpu_gone)
        self.assertNotIn("changed-identity", monitor.cpu_unavailable_samples)


class BoundedWait(Changing):
    def test_a_change_between_its_sweeps_leaves_no_descendant_unsignaled(self):
        listed = processes.snapshot
        calls = []

        def snapshot():
            calls.append(None)
            if len(calls) == 2: self.change()
            return listed()
        child = subprocess.Popen(self.command(900, IGNORE_TERM), start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        deadline = time.monotonic() + stretched(30)
        while not self.told.exists() and time.monotonic() < deadline: time.sleep(0.05)
        with patch.object(processes, "snapshot", snapshot):
            processes.end_tree(child, kill_after=1)
        self.assertEqual(os.environ["TZ"], EAST)
        self.assert_sleeper_ended()


class Readings(Changing):
    def test_cpu_reports_a_process_read_before_the_change_as_reused_unless_it_is_proved(self):
        identities = {os.getpid(): resources.process_start(os.getpid())}
        sightings = processes.Sightings()
        sightings.note({os.getpid(): (1, 1, identities[os.getpid()])})
        self.change()
        self.assertIsNone(progress.cpu(identities))
        found = progress.cpu(identities, proven=sightings.proven)
        self.assertEqual(found[os.getpid()][0], identities[os.getpid()])

    def test_cpu_read_by_ps_takes_the_proof_too(self):
        identities = {os.getpid(): resources.process_start(os.getpid())}
        sightings = processes.Sightings()
        sightings.note({os.getpid(): (1, 1, identities[os.getpid()])})
        self.change()
        with patch.object(progress, "native_readings", return_value=None):
            self.assertIsNone(progress.cpu(identities))
            found = progress.cpu(identities, proven=sightings.proven)
        self.assertEqual(found[os.getpid()][0], identities[os.getpid()])

    def test_the_look_after_saving_evidence_keeps_the_stop_for_a_quiet_process(self):
        sleeper = subprocess.Popen(["/bin/sleep", "900"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        identities = {sleeper.pid: resources.process_start(sleeper.pid)}
        (self.here / "run.log").touch()
        monitor = progress.Monitor({"seconds": 1, "action": "stop"}, self.here / "run.log", None)
        sightings = processes.Sightings()
        sightings.note({sleeper.pid: (1, 1, identities[sleeper.pid])})
        monitor.proven = sightings.proven
        monitor.observe(identities, force=True)
        self.change()
        self.assertFalse(monitor.resumed(lambda: (identities, set(), {}), lambda _seconds: False))

    def test_only_the_process_first_seen_is_proved(self):
        start = resources.process_start(os.getpid())
        sightings = processes.Sightings()
        sightings.note({os.getpid(): (1, 1, start)})
        self.change()
        now = resources.process_start(os.getpid())
        self.assertNotEqual(start, now)
        listed = {os.getpid(): (1, 1, now)}
        self.assertEqual(sightings.restore(dict(listed)), {os.getpid(): (1, 1, start)})
        # Another process at that PID, born at another moment, is left as listed.
        with patch.object(processes, "birth_of", return_value="1.000000"):
            self.assertEqual(sightings.restore(dict(listed)), listed)
            self.assertFalse(sightings.proven(os.getpid(), start))
        # A start the kernel's birth does not print as, as for a PID used again between a listing and the reading
        # of its birth, proves nothing.
        other = processes.Sightings()
        other.note({os.getpid(): (1, 1, start)})
        self.assertIsNone(other.held[os.getpid()][1])
        self.assertEqual(other.restore(dict(listed)), listed)


class Registrations(unittest.TestCase):
    """What other processes register of themselves (supervisor's count, tests run beside the log), written on one
    side of a change and compared with a start first seen on the other."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.here = Path(temp.name).resolve()
        for name in ("testing_directory", "supervisor_directory"):
            directory = patch.object(processes, name, return_value=self.here / name)
            directory.start()
            self.addCleanup(directory.stop)
        with zone(WEST):
            self.identities = {pid: resources.process_start(pid) for pid in (os.getpid(), os.getppid())}
        self.current = {os.getppid(): (1, 1, self.identities[os.getppid()])}

    def test_a_registration_of_tests_counts_across_a_change(self):
        output = self.here / "KIND.log"
        with zone(EAST):
            idle = {os.getppid(): resources.process_start(os.getppid())}
            with processes.reporting(output, idle):
                found, outputs = processes.registered_tests(self.identities, self.current, os.environ)
        self.assertIn(os.getppid(), found)
        self.assertEqual(outputs, (str(output),))

    def test_another_registration_keeps_a_live_one_written_before_the_change(self):
        with zone(WEST), processes.reporting(self.here / "FIRST.log"):
            first, = (self.here / "testing_directory").iterdir()
            other = first.with_name(f"{os.getpid()}-other")
            first.rename(other)
            with zone(EAST), processes.reporting(self.here / "SECOND.log"):
                self.assertTrue(other.exists())
            other.rename(first)

    def test_a_supervisor_registered_after_the_change_is_still_known(self):
        with zone(EAST):
            processes._supervising(1)
            try: found = processes.supervisors(self.identities, os.environ)
            finally: processes._supervising(-1)
        self.assertEqual(found, {os.getpid(): 1})


if __name__ == "__main__":
    unittest.main()

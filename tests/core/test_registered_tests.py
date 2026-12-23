"""Tests that run outside their lane's log, registered with the stall monitor (processes.reporting,
vocaro/queuekeeper#655): what the registration leaves out, for how long, and what the progress record says of it."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401
from queuekeeper import processes, progress, resources

SOMEONE_ELSE = "Mon Jan  1 00:00:00 2000"


class Registration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.here = Path(temp.name).resolve()
        directory = patch.object(processes, "testing_directory", return_value=self.here / "testing")
        directory.start()
        self.addCleanup(directory.stop)
        self.runner, self.emulator = os.getpid(), os.getppid()
        self.identities = {pid: resources.process_start(pid) for pid in (self.runner, self.emulator)}
        # The emulator's child and grandchild, and a process that is no part of it.
        self.identities.update({101: "child", 102: "grandchild", 103: "other"})
        self.current = {101: (self.emulator, 101, "child"), 102: (101, 101, "grandchild"), 103: (1, 103, "other")}
        self.output = self.here / "KIND.log"
        self.output.touch()

    def found(self, identities=None):
        return processes.registered_tests(identities or self.identities, self.current, os.environ)

    def test_it_names_the_idle_processes_and_all_below_them_only_while_it_is_held(self):
        with processes.reporting(self.output, {self.emulator: self.identities[self.emulator]}):
            self.assertEqual(self.found(), ({self.emulator, 101, 102}, (str(self.output),)))
        self.assertEqual(self.found(), (set(), ()))
        self.assertFalse((self.here / "testing").exists())

    def test_each_of_several_emulators_has_a_registration_of_its_own(self):
        second = self.here / "SECOND.log"
        with processes.reporting(self.output, {self.emulator: self.identities[self.emulator]}):
            with processes.reporting(second, {103: "other"}):
                self.assertEqual(self.found(), ({self.emulator, 101, 102, 103}, (str(self.output), str(second))))
            # The one whose tests have ended counts again, and the other is still left out.
            self.assertEqual(self.found(), ({self.emulator, 101, 102}, (str(self.output),)))

    def test_a_process_that_reuses_a_registered_pid_is_left_alone(self):
        with processes.reporting(self.output, {self.emulator: SOMEONE_ELSE}):
            self.assertEqual(self.found(), (set(), (str(self.output),)))

    def test_a_registration_counts_only_while_the_process_that_made_it_runs_in_the_lane(self):
        with processes.reporting(self.output, {self.emulator: self.identities[self.emulator]}):
            entry, = (self.here / "testing").iterdir()
            # Not one of this lane's processes, and another process that took its PID.
            self.assertEqual(self.found({self.emulator: self.identities[self.emulator]}), (set(), ()))
            self.assertEqual(self.found({**self.identities, self.runner: SOMEONE_ELSE}), (set(), ()))
            # What a killed runner left is removed by the next registration.
            left = entry.with_name("999999999-left")
            left.write_text(json.dumps({"pid": 999999999, "start": SOMEONE_ELSE, "output": "x", "idle": {}}))
            with processes.reporting(self.output):
                self.assertFalse(left.exists())
                self.assertEqual(len(list((self.here / "testing").iterdir())), 2)
            self.assertEqual(list((self.here / "testing").iterdir()), [entry])


class Record(unittest.TestCase):
    def test_the_progress_record_names_the_report_that_moved_and_not_what_is_left_out(self):
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory)
            log, report = here / "run.log", here / "KIND.log"
            log.touch()
            report.touch()
            monitor = progress.Monitor({"seconds": 60}, log, here / "progress.json")
            clock = [100.0]
            used = [0]
            def cpu(identities, **_options):
                used[0] += 1
                return {pid: (start, used[0] if pid == 2 else 0) for pid, start in identities.items()}
            def sample(**registered):
                clock[0] += 1
                monitor.observe({1: "runner", 2: "emulator"}, **registered)
                return json.loads((here / "progress.json").read_text())
            with patch.object(progress, "cpu", side_effect=cpu), patch.object(progress.time, "monotonic", lambda: clock[0]), \
                    patch.object(progress.time, "time", lambda: clock[0]):
                sample()
                began = sample(idle={2}, outputs=(str(report),))
                self.assertEqual((began["lastProgress"]["log"], began["lastProgress"]["processes"]), (str(report), []))
                quiet = sample(idle={2}, outputs=(str(report),))
                self.assertEqual((quiet["quietSeconds"], quiet["idleProcesses"]), (1, [2]))
                report.write_text("INSTRUMENTATION_STATUS_CODE: 0\n")
                moved = sample(idle={2}, outputs=(str(report),))
                self.assertEqual((moved["quietSeconds"], moved["lastProgress"]["log"]), (0, str(report)))
                ended = sample()
                self.assertEqual(ended["lastProgress"]["testsEnded"], [str(report)])
                self.assertIsNone(ended["lastProgress"]["log"])
                self.assertNotIn("testReports", ended)


if __name__ == "__main__":
    unittest.main()

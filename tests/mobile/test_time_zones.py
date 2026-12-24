"""Automatic recovery neither takes a running run for gone nor signals a process on a guess after its Mac's time
zone changes (vocaro/queuekeeper#667): every record is made up, and every process named is one the test starts."""
import subprocess
import unittest
from unittest.mock import patch

import host_isolation
from test_support.zones import WEST, EAST, zone

from queuekeeper import resources
from queuekeeper_mobile import upkeep


class Recovery(unittest.TestCase):
    def setUp(self):
        self.child = subprocess.Popen(["/bin/sleep", "600"])
        self.addCleanup(self.child.wait)
        self.addCleanup(self.child.kill)
        with zone(EAST):
            self.start = resources.process_start(self.child.pid)

    def test_a_running_run_is_not_proven_gone(self):
        with zone(WEST):
            self.assertIsNone(upkeep.proof({"hostProcessIdentifier": self.child.pid, "hostProcessStart": self.start}))

    def test_a_process_recorded_in_another_zone_is_neither_signaled_nor_taken_as_ended(self):
        with zone(WEST), patch.object(upkeep.os, "kill") as kill, patch.object(upkeep.os, "killpg") as killpg:
            self.assertIn("not signaled", upkeep._stop({"pid": self.child.pid, "start": self.start}) or "")
        kill.assert_not_called()
        killpg.assert_not_called()


if __name__ == "__main__":
    unittest.main()

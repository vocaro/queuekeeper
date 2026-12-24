"""A device's holder is still itself after its Mac's time zone changes (vocaro/queuekeeper#667): every record is
made up, and every process named is one the test starts."""
import subprocess
import unittest

import host_isolation
from test_support.zones import WEST, CHANGES, zone

from queuekeeper import resources
from queuekeeper_mac_desktop import reservations


class Holders(unittest.TestCase):
    def setUp(self):
        self.child = subprocess.Popen(["/bin/sleep", "600"])
        self.addCleanup(self.child.wait)
        self.addCleanup(self.child.kill)

    def test_a_reservation_s_processes_still_run(self):
        for written, read in CHANGES:
            with self.subTest(written=written, read=read):
                with zone(written):
                    start = resources.process_start(self.child.pid)
                process = {"pid": self.child.pid, "start": start}
                entry = {"state": "held", "activeRun": True, "hostProcessIdentifier": self.child.pid,
                         "hostProcessStart": start, "ownedProcesses": [process]}
                waiting = {"queues": {"a-device": [process]}}
                with zone(read):
                    self.assertEqual(reservations.condition(entry), "active")
                    self.assertEqual(reservations.running(entry), [process])
                    self.assertEqual(reservations.waiting(waiting, "a-device"), [process])


if __name__ == "__main__":
    unittest.main()

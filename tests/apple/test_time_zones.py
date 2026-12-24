"""A run's app registrations stay while it runs after its Mac's time zone changes (vocaro/queuekeeper#667): every
record is made up, and every process named is one the test starts."""
import subprocess
import unittest

import host_isolation
from test_support.zones import WEST, EAST, zone

from queuekeeper import offload_host, resources
from queuekeeper_apple import app_registrations


class Journals(unittest.TestCase):
    def test_a_run_that_recorded_in_another_zone_still_runs(self):
        child = subprocess.Popen(["/bin/sleep", "600"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        with zone(EAST):
            entry = {"pid": child.pid, "start": resources.process_start(child.pid)}
        with zone(WEST):
            table = offload_host.process_table(offload_host.listing(
                ["ps", "-p", str(child.pid), "-o", app_registrations.IDENTITY_FIELDS], 30))
            self.assertTrue(app_registrations.live(entry, table))


if __name__ == "__main__":
    unittest.main()

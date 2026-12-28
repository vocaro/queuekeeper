"""The swap in use and the simulators booted that a lane run keeps as its command starts and ends (vocaro/queuekeeper#514)."""
import os
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 - keeps the tests off the real host

from queuekeeper import cli, host_readings, isolated_execution, offload_host, plugins

SWAP = "total = 8192.00M  used = 2048.00M  free = 6144.00M  (encrypted)"


class ReadingTests(unittest.TestCase):
    def test_a_reading_has_the_swap_and_the_count_a_plugin_gives(self):
        with patch.object(offload_host, "output", return_value=SWAP), \
                patch.object(plugins, "BOOTED_SIMULATORS", [lambda: 4]):
            found = host_readings.take()
        self.assertEqual((found["swapUsedBytes"], found["swapTotalBytes"], found["bootedSimulators"]),
                         (2 * 1024 ** 3, 8 * 1024 ** 3, 4))

    def test_a_mac_without_a_plugin_that_counts_records_no_count(self):
        with patch.object(offload_host, "output", return_value=SWAP), patch.object(plugins, "BOOTED_SIMULATORS", []):
            found = host_readings.take()
        self.assertNotIn("bootedSimulators", found)
        self.assertEqual(found["swapUsedBytes"], 2 * 1024 ** 3)
        self.assertNotIn("simulators", host_readings.words({"start": found, "end": found}))

    def test_counts_are_summed_and_a_plugin_that_fails_or_cannot_say_is_left_out(self):
        def broken(): raise RuntimeError("boom")
        with patch.object(plugins, "BOOTED_SIMULATORS", [lambda: 2, broken, lambda: None, lambda: 3]):
            self.assertEqual(host_readings.booted(), 5)
        with patch.object(plugins, "BOOTED_SIMULATORS", [broken, lambda: None]):
            self.assertIsNone(host_readings.booted())

    def test_simulators_are_not_counted_in_a_disposable_vm(self):
        asked = []
        with patch.object(plugins, "BOOTED_SIMULATORS", [lambda: asked.append(1) or 4]), \
                patch.dict(os.environ, {isolated_execution.GUEST: "/guest/project"}):
            self.assertIsNone(host_readings.booted())
        self.assertEqual(asked, [])

    def test_nothing_readable_is_none(self):
        with patch.object(offload_host, "output", return_value=None), patch.object(plugins, "BOOTED_SIMULATORS", []):
            self.assertIsNone(host_readings.take())

    def test_the_line_says_both_readings(self):
        line = host_readings.words({"start": {"swapUsedBytes": 1 << 30, "bootedSimulators": 0},
                                    "end": {"swapUsedBytes": 3 << 30, "bootedSimulators": 6}})
        self.assertEqual(line, "queuekeeper host: swap used 1.0 GB at start, 3.0 GB at end; "
                               "simulators booted 0 at start, 6 at end")
        self.assertIsNone(host_readings.words({}))
        self.assertIn("unread at end", host_readings.words({"start": {"swapUsedBytes": 1 << 30}}))


class ReceiptTests(unittest.TestCase):
    def test_a_run_keeps_its_readings_in_the_receipt_and_says_them(self):
        receipt = {}
        readings = [{"swapUsedBytes": 1 << 30, "bootedSimulators": 1}, {"swapUsedBytes": 2 << 30, "bootedSimulators": 7}]
        with patch.object(host_readings, "take", side_effect=readings), patch("sys.stderr") as said:
            began = cli.host_readings_began(receipt)
            self.assertEqual(receipt["hostReadings"], {"start": readings[0]})
            cli.host_readings_ended(receipt, began)
        self.assertEqual(receipt["hostReadings"], {"start": readings[0], "end": readings[1]})
        self.assertIn("simulators booted 1 at start, 7 at end", "".join(call.args[0] for call in said.write.call_args_list))

    def test_a_reading_that_fails_never_stops_the_run(self):
        receipt = {}
        with patch.object(host_readings, "take", side_effect=RuntimeError("boom")):
            self.assertIsNone(cli.host_readings_began(receipt))
            cli.host_readings_ended(receipt, None)
        self.assertEqual(receipt, {})


if __name__ == "__main__":
    unittest.main()

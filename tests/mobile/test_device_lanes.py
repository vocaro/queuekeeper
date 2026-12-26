"""What `qk doctor` warns of lanes that use a physical device (vocaro/queuekeeper#113)."""
import sys
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import plugins
from queuekeeper_mobile import device_lanes, doctor

GATE = {"command": ["true"], "timeout": 60}


class DeviceLanes(unittest.TestCase):
    def test_a_gate_that_takes_a_physical_device_warns(self):
        budgeted = {"budgetMinutes": 30, "timeout": 60}
        taking = [["xcodebuild", "test", "--device", "iPad"], ["tool", "--device=iPhone"],
                  ["python3", "scripts/qk", "devices", "take", "iPad", "--", "run"],
                  ["python3", "scripts/qk", "devices", "reserve", "iPhone"]]
        for command in taking:
            with self.subTest(command=command):
                [warning] = device_lanes.warnings(None, {"lanes": {"gate": {"command": command, **budgeted}}})
                self.assertIn("gate takes a physical device", warning)
        # Through a lane group's lane too.
        group = {"lanes": {"device": {"command": taking[0]}, "unit": GATE,
                           "gate": {"parallel": ["unit", "device"], "budgetMinutes": 30}}}
        self.assertEqual(len(device_lanes.warnings(None, group)), 1)
        # The negative controls: a simulator destination, devices named but not taken, a device lane outside gate.
        for command in [["xcodebuild", "test", "-destination", "id=ABC"], ["python3", "scripts/qk", "devices", "status"],
                        ["tool", "--devices-list"]]:
            with self.subTest(command=command):
                self.assertEqual(device_lanes.warnings(None, {"lanes": {"gate": {"command": command, **budgeted}}}), [])
        self.assertEqual(device_lanes.warnings(None, {"lanes": {"gate": {**GATE, **budgeted},
                                                            "device": {"command": taking[0]}}}), [])

    def test_a_gate_that_names_only_simulator_types_does_not_warn(self):
        # vocaro/queuekeeper#113: qk apple simulator-tests's --device names a simulator type the pool supplies.
        budgeted = {"budgetMinutes": 30, "timeout": 60}
        simulators = [["python3", "scripts/qk", "apple", "simulator-tests", "--scheme", "S", "--runtime", "iOS-27-0",
                       "--device", "iPhone-17-Pro", "--device", "iPad-Air-13-inch-M4", "--"],
                      ["qk", "apple", "simulator-tests", "--device=iPhone-17-Pro", "--runtime", "iOS-27-0"],
                      ["python3", "scripts/qk", "apple", "simulator-pool", "take", "--device", "iPhone-17-Pro",
                       "--runtime", "iOS-27-0"]]
        for command in simulators:
            with self.subTest(command=command):
                self.assertFalse(device_lanes.takes_device(command))
                self.assertEqual(device_lanes.warnings(None, {"lanes": {"gate": {"command": command, **budgeted}}}), [])
        group = {"lanes": {"ios-tests": {"command": simulators[0]}, "unit": GATE,
                           "gate": {"parallel": ["unit", "ios-tests"], "budgetMinutes": 30}}}
        self.assertEqual(device_lanes.warnings(None, group), [])
        # The positive controls: a physical device taken beside, or after, a simulator command's options.
        for command in [["python3", "scripts/qk", "devices", "pass", "--device", "iPad", "--", "run"],
                        ["python3", "scripts/qk", "remote", "run", "--device", "iPhone", "ui-tests"],
                        ["python3", "scripts/qk", "devices", "take", "iPad", "--", "python3", "scripts/qk",
                         "apple", "simulator-tests", "--device", "iPhone-17-Pro"],
                        ["python3", "scripts/qk", "apple", "simulator-tests", "--device", "iPhone-17-Pro", "--", "tool",
                         "--device", "iPad"],
                        ["apple", "simulator-tests", "--device", "iPad"]]:
            with self.subTest(command=command):
                self.assertTrue(device_lanes.takes_device(command))
                warnings = device_lanes.warnings(None, {"lanes": {"gate": {"command": command, **budgeted}}})
                self.assertTrue(any("gate takes a physical device" in warning for warning in warnings), warnings)
        mixed = {"lanes": {"ios-tests": {"command": simulators[0]}, "device": {"command": ["tool", "--device", "iPad"]},
                           "gate": {"parallel": ["ios-tests", "device"], "budgetMinutes": 30}}}
        self.assertEqual(len(device_lanes.warnings(None, mixed)), 1)

    def test_a_device_command_is_read_behind_any_launcher(self):
        for command in (["qk", "device-tests", "--device", "x"], [sys.executable, "/kit/bin/qk", "apple", "xctest", "--device", "x"]):
            with self.subTest(command=command): self.assertTrue(device_lanes.takes_device(command))
        self.assertFalse(device_lanes.takes_device(["qk", "apple", "simulator-tests", "iphone", "--device", "x"]))

    def test_a_device_pass_that_would_go_to_another_mac_warns(self):
        lane = {"command": ["python3", "scripts/qk", "devices", "pass", "--", "run"]}
        [warning] = device_lanes.warnings(None, {"lanes": {"device": lane}})
        self.assertIn('device runs a device pass with no "here"', warning)
        for kept in ({"here": "the iPad is here"}, {"resource": "self"}):
            self.assertEqual(device_lanes.warnings(None, {"lanes": {"device": {**lane, **kept}}}), [])

    def test_doctor_asks_for_them_and_may_without_repairs(self):
        with patch.object(plugins, "DOCTOR", []), patch.object(plugins, "DOCTOR_WITHOUT_REPAIRS", {}), \
                patch.object(plugins, "DOCTOR_NOTES", []), patch.object(plugins, "DOCTOR_CHECKS", []):
            doctor.register()
            doctor.register()
            self.assertEqual(plugins.DOCTOR.count(device_lanes.warnings), 1)
            self.assertIs(plugins.DOCTOR_WITHOUT_REPAIRS[device_lanes.warnings], device_lanes.warnings)


if __name__ == "__main__":
    unittest.main()

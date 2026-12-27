"""The names of the Apple plugin's commands, `qk apple ACTION`, and of the Mobile plugin's device pass, `qk devices pass`,
and that what reads a lane's command by its words knows them by those names and not by the ones they had before."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # first, as every test module
from queuekeeper import budgets, cli, lane_coverage, plugins
from queuekeeper_apple import flakes, lane_tests, settings
from queuekeeper_mobile import device_lanes, device_pass
from queuekeeper_mobile import settings as mobile_settings

ACTIONS = {"simulator-tests", "xctest", "simulator-pool", "app", "results", "cursor-tracking", "github-artifacts"}
TESTS = ["--scheme", "App", "--runtime", "iOS-27-0", "--device", "iPhone-17-Pro", "--"]


class Names(unittest.TestCase):
    def test_the_plugins_add_apple_and_devices_and_none_of_the_names_from_before(self):
        # Loaded in a child, as registering adds to hooks that would stay for this process's later tests.
        program = ("import json; from queuekeeper import plugins; plugins.load(['queuekeeper_apple']); print(json.dumps("
                   "[sorted(plugins.GROUPS['apple']), sorted({*plugins.COMMANDS, *plugins.PARSED_COMMANDS})]))")
        done = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True,
                              env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
                              timeout=host_isolation.stretched(60))
        self.assertEqual(done.returncode, 0, done.stderr)
        actions, commands = json.loads(done.stdout)
        self.assertEqual(set(actions), ACTIONS)
        self.assertLessEqual({"apple", "devices"}, set(commands))
        self.assertFalse({*ACTIONS, "device-pass"} & set(commands))

    def test_devices_names_the_pass_in_its_help_and_gives_it_its_words_and_the_project(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(device_pass, "main", return_value=7) as run:
            (Path(folder) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "A"}))
            words = ["--device", "iPad", "--", "tool", "--help"]
            self.assertEqual(cli.main(["--project", folder, "devices", "pass", *words]), 7)
            run.assert_called_once_with(words, folder)
            with contextlib.redirect_stdout(StringIO()) as said, self.assertRaises(SystemExit):
                cli.main(["--project", folder, "devices", "--help"])
            self.assertIn("qk devices pass -h", " ".join(said.getvalue().split()))


class Words(unittest.TestCase):
    def test_a_device_pass_is_found_by_both_its_words_side_by_side(self):
        command = ["python3", "tools/qk_command.py", "devices", "pass", "--device", "iPad", "--", "run"]
        self.assertEqual(budgets.device_pass_at(command), 3)
        self.assertEqual(mobile_settings.lane_devices({"command": command}), ["iPad"])
        self.assertTrue(device_lanes.takes_device(["qk", "devices", "pass"]))
        for other in (["qk", "device-pass", "--device", "iPad"], ["qk", "devices", "status", "pass"], ["qk", "devices"],
                      ["pass", "devices"], []):
            with self.subTest(other=other): self.assertFalse(budgets.passes_devices(other))

    def test_a_simulator_lane_is_known_by_its_new_name_alone(self):
        for launcher in (["qk"], ["python3", "scripts/qk"], ["qk", "--project", "."]):
            with self.subTest(launcher=launcher):
                self.assertIsNotNone(flakes.reruns({"command": [*launcher, "apple", "simulator-tests", *TESTS]}))
                self.assertIsNone(flakes.reruns({"command": [*launcher, "simulator-tests", *TESTS]}))
        lane = {"command": ["qk", "apple", "simulator-tests", *TESTS]}
        self.assertEqual(flakes.reruns(lane).rerun[:3], ["qk", "apple", "simulator-tests"])
        self.assertEqual(settings.remote_environment(lane, ["TEST_RUNNER_A"]), {"TEST_RUNNER_A"})
        self.assertEqual(settings.remote_environment({"command": ["qk", "simulator-tests", *TESTS]}, ["TEST_RUNNER_A"]), set())

    def test_a_package_lane_is_read_by_its_new_name_alone(self):
        self.enterContext(patch.object(plugins, "TEST_READERS", [lane_tests.READER]))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "Package.swift").write_text('// swift-tools-version: 6.0\nlet package = Package(name: "P", targets: [.testTarget(name: "PTests")])\n')
            self.assertIsNotNone(lane_coverage.eng_command(root, ["apple", "xctest"]))
            self.assertIsNotNone(lane_coverage.eng_command(root, ["--project", ".", "apple", "simulator-tests", *TESTS,
                                                                   "-only-testing:AppTests/Smoke"]))
            for old in ("xctest", "simulator-tests"):
                with self.subTest(old=old), self.assertRaisesRegex(lane_coverage.Unread, f"queuekeeper {old},"):
                    lane_coverage.eng_command(root, [old])


if __name__ == "__main__":
    unittest.main()

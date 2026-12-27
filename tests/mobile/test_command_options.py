"""The options the mobile plugin adds to the core's commands."""
from pathlib import Path
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401  Keeps every test out of the host's heavy-work admission.
from queuekeeper import cli, parameters, plugins
from queuekeeper_mobile import command_options

COMMIT = "0123456789abcdef0123456789abcdef01234567"


class OptionTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(plugins.COMMAND_OPTIONS, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        for _ in range(2): command_options.register()

    def read(self, *words):
        return parameters.read(*cli.command_parser(True), list(words), Path.cwd())

    def test_a_series_becomes_the_lanes_own_arguments(self):
        self.assertEqual(plugins.lane_arguments(self.read("run", "tests")), [])
        self.assertEqual(plugins.lane_arguments(self.read("run", "tests", "--repeat", "3")), ["--repeat", "3"])
        with self.assertRaisesRegex(ValueError, "at least 1 run"):
            plugins.lane_arguments(self.read("run", "tests", "--repeat", "0"))

    def test_a_run_on_another_mac_says_which_devices_and_whose(self):
        for command in (["remote", "run", "tests"], ["remote", "admit"]):
            work = plugins.asked(self.read(*command, "--device", "phone", "--device", "tablet", "--device-owner", "me"))
            self.assertEqual((work.devices, work.device_owner, work.commits), (("phone", "tablet"), "me", frozenset()))
            self.assertEqual(plugins.asked(self.read(*command)), plugins.Work())

    def test_a_declared_commit_is_verified_and_names_no_device(self):
        done = lambda said: type("Done", (), {"returncode": 0, "stdout": said})()
        args = self.read("remote", "admit", "--git-commit", f"/a={COMMIT}")
        with patch.object(command_options.subprocess, "run", return_value=done("commit\n")):
            self.assertEqual(plugins.asked(args).commits, {COMMIT.upper()})
        with patch.object(command_options.subprocess, "run", return_value=done("tree\n")), \
                self.assertRaisesRegex(ValueError, "is not a commit in /a"):
            plugins.asked(args)
        with self.assertRaisesRegex(ValueError, "REPOSITORY=SHA"):
            plugins.asked(self.read("remote", "admit", "--git-commit", "/a=short"))


if __name__ == "__main__":
    unittest.main()

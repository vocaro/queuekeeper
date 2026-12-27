"""The options the mobile plugin adds to the core's commands."""
from pathlib import Path
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401  Keeps every test out of the host's heavy-work admission.
from queuekeeper import cli, parameters, plugins
from queuekeeper_mobile import command_options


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


if __name__ == "__main__":
    unittest.main()

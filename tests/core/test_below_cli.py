"""What code below the command layer asks for without importing it: how messages name this Mac, and the loading of a
project's plugins."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import cli, config, offload_host, plugin_approval, plugins, remote, resources, views


class ThisMac(unittest.TestCase):
    def setUp(self):
        for patcher in (patch.dict(os.environ), patch.object(offload_host, "mac_name", return_value="Studio")):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop(remote.DISPATCHER, None)

    def test_work_of_this_macs_own_says_this_mac_and_work_sent_here_the_name_alone(self):
        for name in (offload_host.this_mac_words, cli.this_mac):
            self.assertEqual(name(), "this Mac (Studio)")
        os.environ[remote.DISPATCHER] = "Workstation"
        for name in (offload_host.this_mac_words, cli.this_mac):
            self.assertEqual(name(), "Studio")

    def test_the_variable_is_the_one_a_dispatch_sets(self):
        self.assertEqual((offload_host.DISPATCHER, remote.DISPATCHER), ("QUEUEKEEPER_DISPATCHED_FROM",) * 2)

    def test_a_closed_window_names_this_mac(self):
        waiting = SimpleNamespace(left=lambda: 0, estimate=60, window={}, unrecorded="Nothing ran.")
        with contextlib.redirect_stderr(StringIO()) as error:
            self.assertEqual(plugins.Devices().window_closed("gate", waiting), resources.BUSY)
        self.assertIn("queuekeeper: gate not run on this Mac (Studio): ", error.getvalue())


class ProjectPlugins(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def project(self, name):
        root = self.root / name
        root.mkdir()
        (root / "queuekeeper.json").write_text(json.dumps(
            {"schemaVersion": 1, "plugins": [{"module": "example_plugin", "path": "lib"}]}))
        plugin_approval.Approvals(root).keep([("example_plugin", "lib")], True)
        return root

    def loaded(self, load, folder):
        with patch.object(plugins, "load") as asked:
            load(folder)
        return asked.call_args.args[0]

    def test_a_linked_worktrees_plugins_are_found_from_its_main_checkout(self):
        main, linked = self.project("main"), self.project("linked")
        private = main / ".git/worktrees/linked"
        private.mkdir(parents=True)
        plugin_approval.Approvals(main).keep([("example_plugin", "lib")], True)
        (private / "commondir").write_text("../..\n")
        (linked / ".git").write_text(f"gitdir: {private}\n")
        for load in (config.load_project_plugins,
                     lambda folder: cli.load_plugins(["--project", str(folder)])):
            self.assertEqual(self.loaded(load, linked), [("example_plugin", str(main / "lib"))])
            self.assertEqual(self.loaded(load, main), [("example_plugin", str(main / "lib"))])

    def test_doctor_errors_loads_them_and_says_why_it_could_not(self):
        root = self.project("main")
        with patch.object(plugins, "DOCTOR_CHECKS", []):
            with patch.object(config, "load_project_plugins", return_value=[]) as load:
                self.assertIsNone(views.doctor_errors(str(root))["loadError"])
            load.assert_called_once_with(root)
            with patch.object(config, "load_project_plugins", side_effect=ValueError("no such plugin")):
                self.assertEqual(views.doctor_errors(root)["loadError"], "no such plugin")


if __name__ == "__main__":
    unittest.main()

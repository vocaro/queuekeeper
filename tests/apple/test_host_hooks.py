"""What the Apple plugin gives the core's host program (queuekeeper_apple.host_hooks): the Xcode a dispatch matches,
and the reaper of simulators that another Mac's program runs as part of itself (vocaro/queuekeeper#156). The core runs
no Xcode or simulator tool of its own; tests/integration/test_remote.py's dispatch tests run these end to end."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import host_isolation  # first, as every test module
from queuekeeper import offload_host, plugins, remote
from queuekeeper_apple import host_hooks
from queuekeeper_apple.simulators import reap_host, runtime_host


class XcodeTests(unittest.TestCase):
    def test_this_macs_selected_xcode_is_developer_dir_or_xcode_select_when_it_names_a_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.dict(os.environ, {"DEVELOPER_DIR": folder}), patch.object(runtime_host, "output") as ran:
                self.assertEqual(host_hooks.selected_location(), folder)
            ran.assert_not_called()
            with patch.dict(os.environ, {"DEVELOPER_DIR": ""}), patch.object(runtime_host, "output", return_value=folder) as ran:
                self.assertEqual(host_hooks.selected_location(), folder)
            ran.assert_called_once_with(["xcode-select", "-p"])
            with patch.dict(os.environ, {"DEVELOPER_DIR": "/no/such/Xcode"}):
                self.assertIsNone(host_hooks.selected_location())
            with patch.dict(os.environ, {"DEVELOPER_DIR": ""}), patch.object(runtime_host, "output", return_value=None):
                self.assertIsNone(host_hooks.selected_location())

    def test_a_dispatch_matches_the_xcode_at_the_selected_folder_and_gives_the_work_its_developer_dir(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(runtime_host, "xcode_version", return_value="Xcode 99.0\nBuild version 99A1") as read:
            match = host_hooks.dispatch_match(folder)
            read.assert_called_once_with(folder)
            self.assertEqual(match["environment"], {"DEVELOPER_DIR": folder})
            self.assertEqual(match["reads"]["xcode"], {"command": ["xcrun", "xcodebuild", "-version"],
                                                       "environment": {"DEVELOPER_DIR": folder}, "requires": folder})
            self.assertEqual(match["expected"], {"xcode": "Xcode 99.0\nBuild version 99A1"})
            # What another Mac's host program does with it: a different Xcode there is refused, as it always was.
            refusal = offload_host.match_refusal([match], {"xcode": "Xcode 98.0\nBuild version 98A1"})
            self.assertEqual(str(refusal), f"the Xcode at {folder} is Xcode 98.0 Build version 98A1, not the "
                                           "dispatcher's Xcode 99.0 Build version 99A1")
            self.assertIn("install this Mac's Xcode at that path on another Mac", refusal.fix)
            self.assertIn("is missing, not", str(offload_host.match_refusal([match], {"xcode": None})))
            self.assertIsNone(offload_host.match_refusal([match], {"xcode": "Xcode 99.0\nBuild version 99A1"}))
        self.assertIsNone(host_hooks.dispatch_match(None))

    def test_a_dispatch_from_a_mac_that_cannot_read_its_xcode_asks_nothing_of_the_others_version(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime_host, "xcode_version", return_value=None):
            match = host_hooks.dispatch_match(folder)
        self.assertEqual(match["expected"], {"xcode": None})
        self.assertIsNone(offload_host.match_refusal([match], {"xcode": "Xcode 1"}))

    def test_a_command_that_selects_an_xcode_stays_on_this_mac(self):
        self.assertIn("DEVELOPER_DIR=/X.app", host_hooks.local_environment({"DEVELOPER_DIR": "/X.app"}))
        self.assertIsNone(host_hooks.local_environment({"DEVELOPER_DIR": "", "PATH": "/usr/bin"}))


class BootedSimulatorTests(unittest.TestCase):
    """The count a lane run keeps with its swap figures (vocaro/queuekeeper#514)."""
    def test_it_counts_the_devices_simctl_lists_as_booted_across_runtimes(self):
        listed = json.dumps({"devices": {"iOS-27-0": [{"state": "Booted"}, {"state": "Shutdown"}, {"state": "Booted"}],
                                          "watchOS-12": [{"state": "Booted"}], "tvOS": []}})
        with patch.object(runtime_host, "output", return_value=listed) as ran:
            self.assertEqual(host_hooks.booted_simulators(), 3)
        self.assertEqual(ran.call_args.args[0], ["xcrun", "simctl", "list", "devices", "booted", "-j"])
        with patch.object(runtime_host, "output", return_value=json.dumps({"devices": {}})):
            self.assertEqual(host_hooks.booted_simulators(), 0)

    def test_it_says_nothing_when_simctl_cannot_be_read(self):
        for listed in (None, "", "not json", "[]", json.dumps({"devices": []}), json.dumps({"other": 1})):
            with self.subTest(listed=listed), patch.object(runtime_host, "output", return_value=listed):
                self.assertIsNone(host_hooks.booted_simulators())


class RegistrationTests(unittest.TestCase):
    def hooks(self):
        return types.SimpleNamespace(SELECTED_LOCATION=[], DISPATCH_MATCH=[], LOCAL_ENVIRONMENT=[], HOST_EXTENSIONS=[],
                                     BOOTED_SIMULATORS=[])

    def test_the_apple_plugin_registers_each_hook_once_when_the_core_has_it(self):
        core, reapers = self.hooks(), []
        with patch.object(reap_host, "host", types.SimpleNamespace(REAPERS=reapers)):
            host_hooks.register(core)
            host_hooks.register(core)
        self.assertEqual((core.SELECTED_LOCATION, core.DISPATCH_MATCH, core.LOCAL_ENVIRONMENT, core.HOST_EXTENSIONS),
                         ([host_hooks.selected_location], [host_hooks.dispatch_match], [host_hooks.local_environment],
                          [host_hooks.reap_extension]))
        self.assertEqual(core.BOOTED_SIMULATORS, [host_hooks.booted_simulators])
        self.assertEqual(reapers, [reap_host.reap_simulators])

    def test_the_apple_plugin_registers_with_a_core_that_has_none_of_them(self):
        # An older core selects the Xcode and reaps simulators itself, and has none of these hooks.
        with patch.object(reap_host, "host", types.SimpleNamespace()):
            host_hooks.register(types.SimpleNamespace())

    def test_the_plugin_loaded_here_registers_with_this_core(self):
        # (tests/host_isolation.py loads no plugin by itself; the Apple plugin's own register does.)
        import queuekeeper_apple
        with patch.object(plugins, "SELECTED_LOCATION", []), patch.object(plugins, "DISPATCH_MATCH", []), \
                patch.object(plugins, "LOCAL_ENVIRONMENT", []), patch.object(plugins, "HOST_EXTENSIONS", []), \
                patch.object(plugins, "BOOTED_SIMULATORS", []), patch.object(offload_host, "REAPERS", []):
            for module in ("queuekeeper_mac_desktop", "queuekeeper_mobile"):
                __import__(module)
            queuekeeper_apple.register()
            self.assertEqual(remote.dispatch_match(None), ([], {}))
            self.assertEqual(offload_host.REAPERS, [reap_host.reap_simulators])
            self.assertEqual([name for name, _source in plugins.host_extensions()], ["simulator reap"])
            self.assertIn("DEVELOPER_DIR=", remote.local_environment({"DEVELOPER_DIR": "/X.app"}))


class HostProgramTests(unittest.TestCase):
    def test_the_reaper_runs_as_part_of_the_program_sent_to_another_mac_and_registers_itself_there(self):
        with patch.object(plugins, "HOST_EXTENSIONS", [host_hooks.reap_extension]):
            program = remote.host_program(extended=True)
        # Everything before the program's last statement, which chooses what to run by its request.
        program = program[:program.rindex('\nif __name__ == "__main__":')]
        probe = program + '''
print(json.dumps({"reapers": [reaper.__name__ for reaper in REAPERS],
                  "plugin": __import__("sys").modules.get("queuekeeper") is not None,
                  "report": reap("root", [], dry_run=True, scan=False)}))
'''
        with tempfile.TemporaryDirectory() as home:
            done = subprocess.run([sys.executable, "-S", "-c", probe], capture_output=True, text=True,
                                  cwd=home, env={"HOME": home, "PATH": os.environ["PATH"],
                                                 "QUEUEKEEPER_DEVICE_RECORD": str(Path(home) / "record.json")},
                                  timeout=host_isolation.stretched(60))
        self.assertEqual(done.returncode, 0, done.stderr)
        found = json.loads(done.stdout.splitlines()[-1])
        # Another Mac has no toolkit to import: the extension found the program's own names.
        self.assertEqual((found["reapers"], found["plugin"], found["report"]["problem"], found["report"]["pools"]),
                         (["reap_simulators"], False, None, []))


if __name__ == "__main__":
    unittest.main()

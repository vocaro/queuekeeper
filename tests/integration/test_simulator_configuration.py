"""Simulator pool settings and the devices qk doctor finds outside the pool."""
import contextlib
from io import StringIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- protect host services before test imports
from test_support import apple_host
from queuekeeper import cli, config, disk, plugins
from queuekeeper_apple import disk as apple_disk
from queuekeeper_apple.simulators import pool as simulator_pool
from test_support.doctor import without_agent_host


class SimulatorPoolTests(unittest.TestCase):
    def test_a_key_the_configuration_does_not_know_and_a_pool_with_no_name_are_rejected(self):
        # The fixture already registered the plugins the project names. Keep the loader's record local to this case.
        self.enterContext(patch.object(plugins, "LOADED", list(apple_host.REGISTERS)))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = [{"capabilities": ["simulator-pool"]}, {"toolkit": {"path": "../kit"}}, {"simulatorPool": " Example"},
                     {"simulatorPool": ""}, {"plugins": "queuekeeper_apple"}, {"plugins": ["not a module"]},
                     {"plugins": [{"path": "../kit/src/python"}]}, {"plugins": [{"module": "kit.hooks", "other": 1}]}]
            for case in cases:
                with self.subTest(case):
                    (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", **case}))
                    with self.assertRaises(ValueError): config.load(root)
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "simulatorPool": "Example",
                "plugins": ["queuekeeper_apple", {"module": "kit.hooks", "path": "../kit/src/python"}]}))
            self.assertEqual(config.load(root)["simulatorPool"], "Example")
            self.assertEqual(config.plugins_of(root), [("queuekeeper_apple", None),
                                                          ("kit.hooks", str((root / "../kit/src/python").resolve()))])
            # A linked worktree's plugins are found from its main checkout, and a project that names none, or a
            # folder with no project, gets the default.
            self.assertEqual(config.plugins_of(root, root / "main")[1][1], str((root / "main/../kit/src/python").resolve()))
            # A queue follows its landings unless it says false (vocaro/queuekeeper#159); anything else is refused.
            for value, accepted in [(True, True), (False, True), ("yes", False)]:
                (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                    "lanes": {"gate": {"command": ["true"]}}, "queue": {"followLandings": value},
                    "plugins": ["queuekeeper_apple", {"module": "kit.hooks", "path": "../kit/src/python"}]}))
                with self.subTest(followLandings=value):
                    if accepted: self.assertIs(config.load(root)["queue"]["followLandings"], value)
                    else:
                        with self.assertRaises(ValueError): config.load(root)
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "simulatorPool": "Example",
                "plugins": ["queuekeeper_apple", {"module": "kit.hooks", "path": "../kit/src/python"}]}))
            # The folders beside the project that its plugins load from, which another Mac links (sibling_folders).
            self.assertEqual(config.sibling_folders(root), ["kit"])
            self.assertEqual(config.sibling_variables(root), {"kit": None})
            self.assertEqual(config.sibling_folders(root / "none"), [])
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example"}))
            self.assertEqual(config.plugins_of(root), [])
            self.assertEqual(config.plugins_of(root / "none"), [])

    def test_doctor_warns_while_xcode_default_simulators_exist(self):
        without_agent_host(self)
        default, member = "11111111-2222-3333-4444-555555555555", "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
        stray = "99999999-2222-3333-4444-555555555555"
        listing = {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-2": [
            {"udid": default, "name": "iPhone 17"}, {"udid": member, "name": "Example iPhone 17 Pro 1"},
            {"udid": stray, "name": "Mine"}]}}
        def simctl(*arguments, timeout=600):
            self.assertEqual(arguments, ("list", "devices", "-j"))
            return subprocess.CompletedProcess(arguments, 0, json.dumps(listing), "")
        cases = [(["simulator-pool"], {default}, True), (["simulator-pool"], {"FFFFFFFF-0000-0000-0000-000000000000"}, False),
                 (["simulator-pool"], set(), False), (["measurement"], {default}, False)]
        with tempfile.TemporaryDirectory() as directory:
            for capabilities, defaults, warned in cases:
                with self.subTest(capabilities=capabilities, defaults=defaults):
                    (Path(directory) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                        "integration": "direct-main",
                        **({"simulatorPool": "Example"} if "simulator-pool" in capabilities else {})}))
                    with patch.object(cli.shutil, "which", return_value="/usr/bin/true"), patch.object(cli, "source_identity", return_value={}), \
                            patch.object(simulator_pool, "simctl", side_effect=simctl), \
                            patch.object(simulator_pool, "default_devices", return_value=frozenset(defaults)), \
                            patch.object(disk, "account_home", return_value=Path(directory)), \
                            patch.object(apple_disk, "device_records", return_value={}), \
                            contextlib.redirect_stdout(StringIO()) as output:
                        self.assertEqual(cli.main(["--project", directory, "doctor"]), 0)
                    found = [w for w in json.loads(output.getvalue())["warnings"] if "default simulators" in w]
                    self.assertEqual(bool(found), warned, found)
                    # A simulator in no pool is a note of a project with one, and never a warning (vocaro/queuekeeper#676).
                    noted = [n for n in json.loads(output.getvalue())["notes"] if "no pool Queuekeeper knows" in n]
                    self.assertEqual(bool(noted), "simulator-pool" in capabilities, noted)
                    if noted:
                        self.assertIn(stray, noted[0])
                        self.assertNotIn(member, noted[0])
                        self.assertEqual(default in noted[0], not warned)
                    if warned:
                        self.assertIn(f"1 of Xcode's default simulators exist on this Mac: iPhone 17 (iOS-27-2, {default})",
                                      found[0])
                        self.assertNotIn(member, found[0])

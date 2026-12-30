"""Environment supplied by a project plugin for one command."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- protect host services before test imports
from queuekeeper import cli, plugin_approval


class CommandEnvironmentTests(unittest.TestCase):
    def test_a_command_runs_with_what_the_projects_plugins_add_to_its_environment(self):
        # The plugins are loaded before their additions are read: a lane that generates an Xcode project needs
        # the path the toolkit's hooks name.
        from queuekeeper import plugins
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "project"
            hooks = root.parent / "kit/src/python/examplekit"
            hooks.mkdir(parents=True)
            root.mkdir()
            (hooks / "__init__.py").write_text("")
            (hooks / "hooks.py").write_text(
                "from queuekeeper import plugins\n"
                "def added(): return {'EXAMPLE_KIT_ROOT': 'from the kit'}\n"
                "def register(): plugins.COMMAND_ENVIRONMENT.append(added)\n")
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "plugins": [
                {"module": "examplekit.hooks", "path": "../kit/src/python"}]}))
            plugin_approval.Approvals(root).keep([("examplekit.hooks", "../kit/src/python")], True)
            # The next project must load its own hooks even if it uses this same module name.
            self.enterContext(patch.object(plugins, "LOADED", []))
            self.enterContext(patch.object(plugins, "LEFT_OUT", []))
            self.enterContext(patch.object(plugins, "FOLDERS", []))
            self.enterContext(patch.object(plugins, "COMMAND_ENVIRONMENT", []))
            self.enterContext(patch.object(sys, "path", sys.path.copy()))
            self.enterContext(patch.dict(sys.modules))
            self.enterContext(patch.dict(os.environ))
            os.environ.pop("EXAMPLE_KIT_ROOT", None)
            seen = []
            with patch.object(cli, "perform", side_effect=lambda argv, report: seen.append(
                    os.environ.get("EXAMPLE_KIT_ROOT")) or 0), patch.object(cli.lane_report.Report, "finish"):
                self.assertEqual(cli.main(["--project", str(root), "doctor"]), 0)
            self.assertEqual(seen, ["from the kit"])
            self.assertNotIn("EXAMPLE_KIT_ROOT", os.environ)

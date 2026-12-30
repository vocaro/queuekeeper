"""The commands and parameters shipped plugins add, with the plugin listed, left out, failing to load
and clashing with another."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import host_isolation
from queuekeeper.checkout import source_paths

USES = ("queuekeeper_apple", "queuekeeper_mac_desktop", "queuekeeper_mobile")
COMMAND = "import sys; from queuekeeper import cli; sys.exit(cli.main(sys.argv[1:]))"
# (the command, a parameter of it, the plugin that adds it)
MOVED = ((("run",), "--erase", "queuekeeper_apple"), (("run",), "--repeat", "queuekeeper_mobile"), (("remote", "setup"), "--runtimes", "queuekeeper_apple"),
         (("admit",), "--foreground", "queuekeeper_mac_desktop"), (("remote", "admit"), "--app", "queuekeeper_mac_desktop"),
         (("remote", "run"), "--device", "queuekeeper_mobile"), (("remote", "admit"), "--git-commit", "queuekeeper_mobile"))


class ParameterTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def qk(self, plugins, *words, lanes=None):
        (self.base / "queuekeeper.json").write_text(json.dumps(
            {"schemaVersion": 1, "name": "one", "plugins": plugins, "lanes": lanes or {}}))
        return subprocess.run([sys.executable, "-c", COMMAND, "--project", str(self.base), *words], cwd=self.base,
                              env={**os.environ, "PYTHONPATH": os.pathsep.join(map(str, source_paths()))},
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=host_isolation.stretched(120))

    def plugin(self, name, body):
        (self.base / "hooks").mkdir(exist_ok=True)
        (self.base / f"hooks/{name}.py").write_text(body)
        return {"module": name, "path": "hooks"}

    def test_a_command_missing_from_the_project_names_the_plugin_that_provides_it(self):
        # Mobile extends devices, but Mac desktop alone provides status (#750).
        enabled = self.qk(["queuekeeper_mac_desktop"], "devices", "status", "--help")
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertIn("--mine", enabled.stdout)
        for words, owner in ((("devices", "status", "--mine"), "queuekeeper_mac_desktop"),
                             (("keychain", "--help"), "queuekeeper_mac_desktop"),
                             (("apple", "--help"), "queuekeeper_apple")):
            with self.subTest(command=words[0]):
                done = self.qk([], *words)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn(f"qk {words[0]} is unavailable", done.stderr)
                self.assertIn(f"this project does not enable the {owner} plugin", done.stderr)
                self.assertIn("qk --project PATH", done.stderr)
                self.assertNotIn("invalid choice", done.stderr)

    def test_a_mistyped_command_gets_the_usual_error_without_a_plugin_hint(self):
        done = self.qk([], "devcies", "status", "--mine")
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("invalid choice: 'devcies'", done.stderr)
        self.assertIn("qk help lists the commands", done.stderr)
        self.assertNotIn("plugin", done.stderr)

    def test_a_parameter_is_listed_with_its_plugin_and_neither_listed_nor_taken_without_it(self):
        for command, name, owner in MOVED:
            with self.subTest(command=command, name=name):
                listed = self.qk([owner], *command, "--help")
                self.assertEqual(listed.returncode, 0, listed.stderr)
                self.assertIn(name, listed.stdout)
                self.assertIn(f"options of the {owner} plugin", listed.stdout)
                without = self.qk([], *command, "--help")
                self.assertEqual(without.returncode, 0, without.stderr)
                self.assertNotIn(name, without.stdout)
                refused = self.qk([], *command, f"{name}=1", *(["unit"] if command[-1] == "run" else []),
                                  lanes={"unit": {"command": ["true"]}})
                self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
                self.assertIn(f"{name} is an option of qk {' '.join(command)} that the {owner} plugin adds", refused.stderr)
                self.assertIn(f"list {owner}", refused.stderr)

    def test_an_operation_is_there_only_with_its_plugin(self):
        self.assertIn("--capture-runner", self.qk(["queuekeeper_mac_desktop"], "remote", "foreground", "--help").stdout)
        refused = self.qk([], "remote", "foreground")
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("qk remote foreground is an operation that the queuekeeper_mac_desktop plugin adds", refused.stderr)

    def test_a_plugin_that_fails_to_load_stops_the_command_and_leaves_help_without_its_options(self):
        broken = self.plugin("broken_paint", "raise RuntimeError('no paint')\n")
        lanes = {"unit": {"command": ["true"]}}
        done = self.qk([broken], "run", "--colour", "red", "unit", lanes=lanes)
        self.assertEqual(done.returncode, 70, done.stdout + done.stderr)
        self.assertIn("no paint", done.stderr)
        done = self.qk([broken], "run", "--help", lanes=lanes)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("--colour", done.stdout)

    def test_two_plugins_that_claim_one_option_stop_the_command_and_are_named(self):
        body = ("from queuekeeper import plugins\nclass Colour(plugins.Options):\n    command = ('run',)\n"
                "    def add(self, parser): parser.add_argument('--colour')\ndef register(): plugins.add_options(Colour())\n")
        both = [self.plugin(name, body) for name in ("first_paint", "second_paint")]
        done = self.qk(both, "run", "unit", lanes={"unit": {"command": ["true"]}})
        self.assertEqual(done.returncode, 70, done.stdout + done.stderr)
        self.assertIn("second_paint adds --colour to qk run, which first_paint already does", done.stderr)


if __name__ == "__main__":
    unittest.main()

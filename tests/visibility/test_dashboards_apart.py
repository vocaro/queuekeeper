"""The web dashboard, the Claude pane and the Codex pane, each without the other two (vocaro/queuekeeper#686)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # first, as every test module
from queuekeeper import checkout

USES = ("queuekeeper_dashboard", "queuekeeper_claude_pane", "queuekeeper_codex_pane")

FEATURES = {"dashboard": "queuekeeper_dashboard", "claude-pane": "queuekeeper_claude_pane",
            "codex-pane": "queuekeeper_codex_pane"}
# Loads one feature with every module of it, and prints the commands and hooks there are and the packages imported.
ALONE = """import importlib, json, pkgutil, sys
from queuekeeper import plugins
plugins.load([sys.argv[1]])
package = sys.modules[sys.argv[1]]
for one in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
    importlib.import_module(one.name)
print(json.dumps([sorted(plugins.COMMANDS), len(plugins.AFTER_EVENT), sorted({name.split(".")[0] for name in sys.modules})]))
"""


class Apart(unittest.TestCase):
    def test_each_loads_with_neither_of_the_others_on_the_import_path(self):
        for name, package in FEATURES.items():
            with self.subTest(name):
                paths = os.pathsep.join(map(str, checkout.python_roots(package)))
                ran = subprocess.run([sys.executable, "-c", ALONE, package], capture_output=True, text=True,
                                     env={**os.environ, "PYTHONPATH": paths}, timeout=host_isolation.stretched(30))
                self.assertEqual(ran.returncode, 0, ran.stderr)
                commands, hooks, packages = json.loads(ran.stdout)
                self.assertEqual((commands, hooks), ([name], 1))
                self.assertEqual({package, "queuekeeper_sections"}, set(packages) & {*FEATURES.values(), "queuekeeper_sections"})

    def test_the_library_adds_its_hook_once_for_all_three(self):
        paths = os.pathsep.join(map(str, checkout.python_roots(*FEATURES.values())))
        ran = subprocess.run([sys.executable, "-c", "import sys; from queuekeeper import plugins; "
                              "plugins.load(sys.argv[1:]); print(len(plugins.AFTER_EVENT))", *FEATURES.values()],
                             capture_output=True, text=True, env={**os.environ, "PYTHONPATH": paths},
                             timeout=host_isolation.stretched(30))
        self.assertEqual(ran.stdout, "1\n", ran.stderr)


if __name__ == "__main__":
    unittest.main()

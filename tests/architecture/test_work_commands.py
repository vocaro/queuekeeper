"""Each command that the shipped plugins say runs the project's work (plugins.WORK and plugins.RUNNERS) is one `qk` has:
a name left behind by a rename matches nothing, so the command would leave the project's own plugins out unnoticed."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

import host_isolation  # noqa: F401 -- first, as every test module

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = ["queuekeeper_android", "queuekeeper_apple", "queuekeeper_mac_desktop", "queuekeeper_mobile", "queuekeeper_unity"]
# Registering changes the core's tables, so it is done in a process of its own.
LISTED = """import contextlib, io, json, sys
from queuekeeper import plugins
plugins.load(json.loads(sys.argv[1]))
found = {}
for words in sorted(plugins.WORK | plugins.RUNNERS):
    said = io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        try: status = plugins.COMMANDS[words[0]][1]([*words[1:], "--help"], None)
        except SystemExit as ended: status = ended.code
        except KeyError: status = "no such command"
    found[" ".join(words)] = [status, said.getvalue()]
print(json.dumps(found))
"""


class WorkCommandTests(unittest.TestCase):
    def test_each_command_listed_as_the_projects_work_exists(self):
        done = subprocess.run([sys.executable, "-c", LISTED, json.dumps(SHIPPED)], capture_output=True, text=True, cwd=ROOT,
                              timeout=host_isolation.stretched(60))
        self.assertEqual(done.returncode, 0, done.stderr)
        found = json.loads(done.stdout)
        self.assertLessEqual({"apple app build", "apple xctest", "devices pass", "unity open"}, set(found))
        for words, (status, said) in found.items():
            with self.subTest(words):
                self.assertIn(status, (0, None), said)
                self.assertIn(f"usage: qk {words}", " ".join(said.split()))

"""The Mac desktop plugin alone says what a Mac's foreground observations mean (queuekeeper_mac_desktop/readiness.py),
in one file that another Mac's Python 3.9 runs before any checkout (vocaro/queuekeeper#623)."""
import host_isolation  # noqa: F401 -- first, as every test module

import ast
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "src/python/queuekeeper"
PROBE = ROOT / "plugins/mac-desktop/src/queuekeeper_mac_desktop/readiness.py"
# The desktop settings whose meaning the readiness rules decide.
SETTINGS = ("automationmodetool", "com.apple.VoiceOverTraining", "doNotShowSplashScreen", "AppleDictationAutoEnable")


def settings_read(source):
    """(line, setting) for each string in source that names one of SETTINGS, docstrings and comments aside."""
    tree = ast.parse(source)
    prose = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    return [(node.lineno, name) for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in prose
            for name in SETTINGS if name in node.value]


def outside_standard_library(source):
    """The modules source imports that another Mac does not have before a checkout."""
    found = set()
    for node in ast.walk(ast.parse(source, feature_version=(3, 9))):
        if isinstance(node, ast.Import): found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom): found.add("." * node.level + (node.module or ""))
    return sorted(name for name in found if name.split(".")[0] not in sys.stdlib_module_names)


class DesktopReadiness(unittest.TestCase):
    def test_the_core_reads_no_desktop_setting_that_readiness_judges(self):
        found = [f"{path.relative_to(ROOT)}:{line} reads {name}" for path in sorted(CORE.rglob("*.py"))
                 for line, name in settings_read(path.read_text())]
        self.assertEqual(found, [], "the core observes what any Mac can say of itself; read and judge a desktop "
                                    "setting in queuekeeper_mac_desktop/readiness.py instead")

    def test_the_setting_check_finds_a_read_and_passes_prose(self):
        self.assertEqual(settings_read('"""automationmodetool"""\noutput(["automationmodetool"])\n'),
                         [(2, "automationmodetool")])

    def test_the_probe_imports_only_the_standard_library_and_parses_as_python_3_9(self):
        self.assertEqual(outside_standard_library(PROBE.read_text()), [],
                         "readiness.py is sent alone to another Mac; take what it needs as an observation in its request")

    def test_the_import_check_finds_the_toolkit_and_a_relative_import(self):
        self.assertEqual(outside_standard_library("import json\nfrom queuekeeper import offload_host\nfrom . import x\n"),
                         [".", "queuekeeper"])

    def test_the_toolkit_finds_the_probe_with_no_plugin_loaded(self):
        probe = ("from queuekeeper import config, providers, remote\n"
                 "assert config.PLUGINS == ()\n"
                 "print(providers.readiness_program())\n")
        done = subprocess.run([sys.executable, "-S", "-c", probe], cwd=ROOT / "tests", capture_output=True, text=True,
                              env={**os.environ, "PYTHONPATH": str(ROOT / "src/python")},
                              timeout=host_isolation.stretched(60))
        self.assertEqual((done.returncode, done.stdout.strip()), (0, str(PROBE)), done.stderr)


if __name__ == "__main__":
    unittest.main()

"""The tests of what the device record does for every platform need neither Apple nor Android (vocaro/queuekeeper#622),
so that a change for one platform cannot become what the shared code is tested through.

architecture.test_test_ownership keeps the imports of these suites and their fixtures from reaching a platform plugin,
as neither mobile nor mac-desktop requires one. It does not see a program a test starts, which this reads: each string
that imports or runs a platform plugin."""
import ast
from pathlib import Path
import re
import unittest

import host_isolation  # noqa: F401  Keeps every test out of the host's heavy-work admission.

TESTS = Path(__file__).resolve().parents[1]
# The suites of the shared record: the Mac desktop plugin's, and the mobile plugin's over a platform of the tests' own.
SHARED = ("mac_desktop/test_reservations.py", *(f"mobile/{path.name}" for path in (TESTS / "mobile").glob("test_*.py")))
# An import of a platform plugin, in a script a test hands to another process.
PLATFORM = re.compile(r"\b(?:from|import|-m)\s+(queuekeeper_(?:apple|android)[\w.]*)")


def fixtures(source):
    """The test_support modules source imports, as paths under tests."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "test_support":
            names = [node.module] + [f"{node.module}.{name.name}" for name in node.names]
        elif isinstance(node, ast.Import):
            names = [name.name for name in node.names if name.name.startswith("test_support.")]
        else: continue
        found.update(name.replace(".", "/") + ".py" for name in names)
    return {name for name in found if (TESTS / name).is_file()}


def in_strings(source):
    """The platform modules the strings of source import or run, the parts of an f-string among them."""
    return sorted({module for node in ast.walk(ast.parse(source))
                   if isinstance(node, ast.Constant) and isinstance(node.value, str)
                   for module in PLATFORM.findall(node.value)})


def platform_scripts(names, read=lambda name: (TESTS / name).read_text()):
    """{file: platform modules its programs import} over names and every fixture they reach."""
    found, waiting, seen = {}, list(names), set()
    while waiting:
        name = waiting.pop()
        if name in seen: continue
        seen.add(name)
        source = read(name)
        if modules := in_strings(source): found[name] = modules
        waiting.extend(fixtures(source))
    return found


class PortableDeviceTests(unittest.TestCase):
    def test_no_program_the_shared_record_tests_start_imports_a_platform_plugin(self):
        self.assertIn("mobile/test_device_record.py", SHARED)
        self.assertEqual(platform_scripts(SHARED), {},
                         "a program a shared device record test or a fixture of one starts imports a platform plugin: "
                         "use test_support.fake_platform.Fake, or move the test to tests/apple or tests/android")

    def test_a_program_is_found_in_a_suite_and_its_fixtures(self):
        sources = {"mobile/test_one.py": "from test_support import devices\n",
                   "test_support/devices.py": 'CHECK = "def check():\\n    from queuekeeper_apple import x"\n',
                   "mobile/test_two.py": 'SCRIPT = f"import os; from queuekeeper_android import {name}"\n'}
        self.assertEqual(platform_scripts(["mobile/test_one.py", "mobile/test_two.py"], sources.__getitem__),
                         {"test_support/devices.py": ["queuekeeper_apple"], "mobile/test_two.py": ["queuekeeper_android"]})


if __name__ == "__main__":
    unittest.main()

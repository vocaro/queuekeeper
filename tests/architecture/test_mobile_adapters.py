"""The mobile plugin names no platform: each declares its standalone adapter itself (vocaro/queuekeeper#615)."""
import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest

import host_isolation

ROOT = Path(__file__).resolve().parents[2]
COMPONENTS = json.loads((ROOT / "queuekeeper-workspace.json").read_text())
SHARED, GROUP, KEY = "queuekeeper_mobile", "queuekeeper.mobile_platforms", "mobile_platform"
APPLE, ANDROID = "queuekeeper_apple", "queuekeeper_android"
# A hardware UDID and an adb serial that name no device.
UDID, SERIAL = "00008120-0000000000000001", "ZZZ9ABSENT0017"


def dependents(name):
    """The components that require name, directly or through another."""
    def requires(each):
        return {found for one in COMPONENTS[each]["requires"] for found in {one, *requires(one)}}
    return {each for each in COMPONENTS if name in requires(each)}


def reverse_bindings(source):
    """Each line where the shared plugin's source names, as code, a module of a plugin that builds on it: an import or
    a string that is one's name, such as a list of modules to import. Prose that mentions one is not a binding."""
    packages = "|".join(sorted(dependents(SHARED)))
    named = re.compile(rf"(?:{packages})(?:\.\w+)*\.?(?::\w+)?")
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import): words = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom): words = [node.module] if node.module and not node.level else []
        elif isinstance(node, ast.Constant) and isinstance(node.value, str): words = [node.value]
        else: continue
        found.extend((node.lineno, word) for word in words if named.fullmatch(word))
    return found


class Declarations(unittest.TestCase):
    def test_the_shared_plugin_names_no_platform_that_builds_on_it(self):
        base = ROOT / COMPONENTS[SHARED]["source"]
        found = [f"{path.relative_to(ROOT)}:{line} names {name}" for path in sorted((base / SHARED).rglob("*.py"))
                 for line, name in reverse_bindings(path.read_text())]
        self.assertEqual(found, [], f"the mobile plugin names a plugin that builds on it. Declare the adapter in that "
                                    f"plugin instead: `{KEY}` in queuekeeper-workspace.json and the `{GROUP}` entry "
                                    "point in its pyproject.toml (doc/developer_guide.md, \"Mobile platform "
                                    "adapters\")")

    def test_the_rule_finds_each_way_to_name_a_platform_and_leaves_prose(self):
        for source in ('SHIPPED = ("queuekeeper_apple.apple_platform",)', 'import queuekeeper_android.adb',
                       'from queuekeeper_apple import apple_platform', 'importlib.import_module("queuekeeper_android")',
                       'importlib.import_module(f"queuekeeper_apple.{name}")', 'x = "queuekeeper_apple.lane:register"'):
            with self.subTest(source=source): self.assertTrue(reverse_bindings(source))
        for source in ('"""The Apple plugin (queuekeeper_apple) registers."""', '# queuekeeper_apple',
                       'print("queuekeeper_apple is not installed")', 'from queuekeeper_mac_desktop import reservations'):
            with self.subTest(source=source): self.assertEqual(reverse_bindings(source), [])

    def test_the_checkout_and_the_distributions_declare_the_same_adapters(self):
        declared = []
        for name, item in COMPONENTS.items():
            folder = ROOT / item["source"]
            project = tomllib.loads((folder.parent / "pyproject.toml").read_text())["project"]
            with self.subTest(component=name):
                self.assertEqual(project.get("entry-points", {}).get(GROUP, {}), item.get(KEY, {}))
            for adapter, module in item.get(KEY, {}).items():
                declared.append(adapter)
                self.assertIn(name, dependents(SHARED))
                self.assertEqual(module.partition(".")[0], name)
                self.assertIn("platforms.register(", (folder / f"{module.replace('.', '/')}.py").read_text())
        self.assertEqual(sorted(declared), ["android", "apple"])
        # No platform is a dependency of the shared plugin.
        self.assertEqual(COMPONENTS[SHARED]["requires"], ["queuekeeper_mac_desktop"])


class Standalone(unittest.TestCase):
    """Processes that see only the named components, with no site packages, against a device record of their own."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)

    def probe(self, code, *platforms, extra=()):
        names = {SHARED, *COMPONENTS[SHARED]["requires"]}
        for name in platforms: names |= {name, *COMPONENTS[name]["requires"]}
        paths = [ROOT / "src/python", *(ROOT / COMPONENTS[name]["source"] for name in sorted(names)), *extra]
        environment = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, paths)),
                       "QUEUEKEEPER_DEVICE_RECORD": str(self.base / "record.json")}
        done = subprocess.run([sys.executable, "-S", "-c", code], cwd=self.base, env=environment, capture_output=True,
                              text=True, timeout=host_isolation.stretched(60))
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.splitlines()[-1])

    CLASSIFY = f'''
import json
from queuekeeper_mobile import platforms
print(json.dumps({{"on": [platform.name for platform in platforms.PLATFORMS],
                   "owners": [platforms.of({UDID!r}).name, platforms.of({SERIAL!r}).name]}}))
'''

    def test_each_standalone_command_switches_on_the_platforms_present_once_in_name_order(self):
        for present, on, owners in (((), [], ["none", "none"]), ((APPLE,), ["apple"], ["apple", "none"]),
                                    ((ANDROID,), ["android"], ["none", "android"]),
                                    ((APPLE, ANDROID), ["android", "apple"], ["apple", "android"])):
            for command in ('devices.main(["path"])', "upkeep.main()", "platforms.discover(); platforms.discover()"):
                with self.subTest(present=present, command=command):
                    found = self.probe("from queuekeeper_mobile import devices, platforms, upkeep\n"
                                       f"{command}\n{self.CLASSIFY}", *present)
                    self.assertEqual(found, {"on": on, "owners": owners})

    def test_installed_metadata_finds_what_the_checkout_does_and_leaves_out_an_absent_package(self):
        site = self.base / "site"
        for name in (APPLE, ANDROID):
            project = tomllib.loads((ROOT / COMPONENTS[name]["source"]).parent.joinpath("pyproject.toml").read_text())
            info = site / f"{name}-{project['project']['version']}.dist-info"
            info.mkdir(parents=True)
            (info / "METADATA").write_text(f"Name: {project['project']['name']}\n")
            (info / "entry_points.txt").write_text(f"[{GROUP}]\n" + "".join(
                f"{key} = {value}\n" for key, value in project["project"]["entry-points"][GROUP].items()))
        # An installed Queuekeeper has no workspace manifest.
        code = ("import json\nfrom queuekeeper_mobile import platforms\nplatforms.components = dict\n"
                "print(json.dumps(platforms.available()))")
        declared = {key: value for name in (APPLE, ANDROID) for key, value in COMPONENTS[name][KEY].items()}
        both = self.probe(code, APPLE, ANDROID, extra=[site])
        self.assertEqual(list(both.items()), sorted(declared.items()))
        self.assertEqual(list(self.probe(code, ANDROID, extra=[site])), ["android"])

    def test_a_project_that_lists_one_platform_does_not_gain_the_other_on_disk(self):
        for listed, held, other in ((APPLE, UDID, SERIAL), (ANDROID, SERIAL, UDID)):
            with self.subTest(listed=listed):
                project = self.base / listed
                project.mkdir()
                (project / "queuekeeper.json").write_text(json.dumps(
                    {"schemaVersion": 1, "name": "one", "plugins": [listed], "lanes": {}}))
                code = f'''
import json
from datetime import datetime, timedelta, timezone
from queuekeeper import cli
from queuekeeper_mobile import devices, platforms
assert cli.main(["--project", {str(project)!r}, "devices", "path"]) == 0
record, later = devices.Record(), (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
record.reserve("own-{listed}", owner="a", revision=0, purpose="p", release_by=later, device={held!r})
try:
    record.reserve("other-{listed}", owner="a", revision=0, purpose="p", release_by=later, device={other!r})
    refused = False
except ValueError:
    refused = True
print(json.dumps({{"on": [platform.name for platform in platforms.PLATFORMS], "refused": refused}}))
'''
                found = self.probe(code, APPLE, ANDROID)
                self.assertEqual(found, {"on": [listed.removeprefix("queuekeeper_")], "refused": True})


if __name__ == "__main__":
    unittest.main()

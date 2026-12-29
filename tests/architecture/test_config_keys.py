"""Each configuration key a shipped plugin adds is registered by the plugin the core says owns it, and by no other,
and the schema lists it (vocaro/queuekeeper#616; the developer guide's "Adding a configuration key").

The core declares the owners (config.PLUGIN_CONFIG_KEYS and PLUGIN_LANE_KEYS), each plugin registers a validator
(plugins.CONFIG_KEYS and LANE_KEYS), and an editor reads src/python/queuekeeper/queuekeeper.schema.json without loading either. What
each package registers is read in a fresh Python process, apart from what the packages in its REQUIRES register, so
that nothing this process has already loaded can stand in for a package that stopped registering a key."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

import host_isolation  # noqa: F401 -- first, as every test module

from queuekeeper import config

ROOT = Path(__file__).resolve().parents[2]
COMPONENTS = json.loads((ROOT / "queuekeeper-workspace.json").read_text())
SOURCES = [ROOT / "src/python", *(ROOT / item["source"] for item in COMPONENTS.values())]
SCHEMA = ROOT / "src/python/queuekeeper/queuekeeper.schema.json"
GUIDE = "doc/developer_guide.md#adding-a-configuration-key"
TABLES = {"top-level": "config.PLUGIN_CONFIG_KEYS", "lane": "config.PLUGIN_LANE_KEYS"}

# What one package registers. Its REQUIRES load first and are set aside; then its own register() starts from empty
# tables, so that a key it registers over a dependency's, even behind an "if not there yet", counts as its own.
PROBE = """
import importlib, json, sys
from queuekeeper import plugins

writes = []

class Table(dict):
    def __init__(self, surface):
        super().__init__()
        self.surface = surface

    def __setitem__(self, key, value):
        writes.append((self.surface, key))
        super().__setitem__(key, value)

    def update(self, *others, **named):
        for key, value in dict(*others, **named).items(): self[key] = value

    def setdefault(self, key, value=None):
        if key not in self: self[key] = value
        return self[key]

plugins.CONFIG_KEYS, plugins.LANE_KEYS = Table("top-level"), Table("lane")
name = sys.argv[1]
module = importlib.import_module(name)
imported, writes[:] = list(writes), []
requires = list(getattr(module, "REQUIRES", ()))
plugins.load(requires)
inherited, writes[:] = list(writes), []
plugins.CONFIG_KEYS.clear()
plugins.LANE_KEYS.clear()
module.register()
print(json.dumps({"requires": requires, "own": imported + writes, "inherited": inherited}))
"""

# What parse says of each case, [name, configuration], in a process that has loaded no plugin but those parse loads.
# owners adds to the core's declarations, for a fixture's packages.
PARSE = """
import json, sys
from queuekeeper import config, plugins

request = json.load(sys.stdin)
config.PLUGIN_CONFIG_KEYS.update(request["owners"].get("top-level", {}))
config.PLUGIN_LANE_KEYS.update(request["owners"].get("lane", {}))
config.LANE_KEYS |= set(request["owners"].get("lane", {}))
found = {}
for name, value in request["cases"]:
    try: config.parse(json.dumps(value))
    except ValueError as error: found[name] = str(error)
    else: found[name] = None
print(json.dumps(found))
"""


def child(source, *arguments, given=None, folders=()):
    """The JSON that source prints in a fresh Python, which imports from this tree and from folders."""
    path = os.pathsep.join([*map(str, [*folders, *SOURCES]), *filter(None, [os.environ.get("PYTHONPATH")])])
    done = subprocess.run([sys.executable, "-c", source, *arguments], cwd=ROOT, env={**os.environ, "PYTHONPATH": path},
                          input=None if given is None else json.dumps(given), capture_output=True, text=True,
                          timeout=host_isolation.stretched(60))
    if done.returncode: raise AssertionError(f"a fresh Python failed:\n{done.stderr}")
    return json.loads(done.stdout.splitlines()[-1])


def schema_keys(schema):
    """{surface: the keys the schema lists}: a lane's are its properties that a command lane may give."""
    lane = schema["properties"]["lanes"]["additionalProperties"]
    command = next(form for form in lane["oneOf"] if form["required"] == ["command"])
    return {"top-level": set(schema["properties"]),
            "lane": set(lane["properties"]) & set(command["propertyNames"]["enum"])}


def drift(surface, owners, registered, core, schema):
    """Each way surface's keys disagree, as a line that says what to do. owners is {key: package} as the core declares
    it, registered is [(package, key)] with each package's own registrations, core is the keys the core takes without
    a plugin and schema the keys the schema lists."""
    table, found, writers = TABLES[surface], [], {}
    for package, key in registered: writers.setdefault(key, []).append(package)
    for key in sorted(set(owners) - set(writers)):
        found.append(f"missing: {table} says {owners[key]} adds the {surface} key {key}, and no package registers it: "
                     f"register it in {owners[key]}, or drop the declaration ({GUIDE})")
    for key, packages in sorted(writers.items()):
        named = ", ".join(sorted(packages))
        if key not in owners:
            found.append(f"unexpected: {named} registers the {surface} key {key}, which {table} does not declare: "
                         f"declare its owner there, or stop registering it ({GUIDE})")
            continue
        if len(packages) > 1:
            found.append(f"duplicated: the {surface} key {key} is registered more than once, by {named}: only "
                         f"{owners[key]} registers it, and a package that needs it names {owners[key]} in REQUIRES "
                         f"({GUIDE})")
        if owners[key] not in packages:
            found.append(f"misattributed: {named} registers the {surface} key {key}, which {table} says is "
                         f"{owners[key]}'s: move the registration or correct the declaration ({GUIDE})")
    listed = set(core) | set(owners)
    for key in sorted(listed - set(schema)):
        found.append(f"schema: {SCHEMA.name} lacks the {surface} key {key}, which the parser takes: list it there "
                     f"({GUIDE})")
    for key in sorted(set(schema) - listed):
        found.append(f"schema: {SCHEMA.name} lists the {surface} key {key}, which neither the core nor {table} "
                     f"declares: declare it, or remove it from the schema ({GUIDE})")
    for key in sorted(set(core) & set(owners)):
        found.append(f"duplicated: the {surface} key {key} is both the core's own and {owners[key]}'s in {table}")
    return found


def closure(package, requires):
    """package and everything it requires, transitively."""
    found = {package}
    for needed in requires[package]: found |= closure(needed, requires)
    return found


class ShippedKeys(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reports = {name: child(PROBE, name) for name in COMPONENTS}

    def owners(self):
        return {"top-level": config.PLUGIN_CONFIG_KEYS, "lane": config.PLUGIN_LANE_KEYS}

    def test_each_key_is_registered_by_its_declared_owner_alone_and_listed_in_the_schema(self):
        listed = schema_keys(json.loads(SCHEMA.read_text()))
        core = {"top-level": config.TOP_LEVEL_KEYS, "lane": config.LANE_KEYS - set(config.PLUGIN_LANE_KEYS)}
        for surface, owners in self.owners().items():
            registered = [(name, key) for name, report in self.reports.items()
                          for where, key in report["own"] if where == surface]
            with self.subTest(surface):
                self.assertEqual(drift(surface, owners, registered, core[surface], listed[surface]), [])
        # A declared lane key that LANE_KEYS lacks would be refused as an invalid lane, without its plugin's name.
        self.assertEqual(set(config.PLUGIN_LANE_KEYS) - config.LANE_KEYS, set())

    def test_a_package_inherits_exactly_the_keys_of_what_it_requires(self):
        requires = {name: item["requires"] for name, item in COMPONENTS.items()}
        for name, report in self.reports.items():
            with self.subTest(name):
                self.assertEqual(sorted(report["requires"]), sorted(requires[name]))
                needed = closure(name, requires) - {name}
                self.assertEqual({tuple(item) for item in report["inherited"]},
                                 {(surface, key) for surface, owners in self.owners().items()
                                  for key, owner in owners.items() if owner in needed})

    def test_each_key_is_taken_with_its_provider_and_refused_naming_it_without(self):
        # A valid value of each key. A new key needs one here.
        top = {"unity": {}, "app": {"project": "App.xcodeproj", "mac": {"scheme": "App"}}, "simulatorPool": "Pool",
               "githubArtifacts": ["Package"],
               "android": {}, "emulatorPool": "Pool", "emulatorRetention": {}}
        lane = {"display": True, "unity": True, "devices": ["iPhone"], "deviceRunMinutes": 5, "idioms": "why",
                "dimensions": "why"}
        self.assertEqual((set(top), set(lane)), (set(config.PLUGIN_CONFIG_KEYS), set(config.PLUGIN_LANE_KEYS)),
                         "give each plugin key a valid value here")

        def project(listed, **keys):
            return {"schemaVersion": 1, "name": "Project", "plugins": listed, **keys}

        def one_lane(key):
            # deviceRunMinutes bounds a device lane, so it comes with devices, whose owner it shares.
            beside = {"devices": lane["devices"]} if key == "deviceRunMinutes" else {}
            return {"ui": {"command": ["true"], **beside, key: lane[key]}}

        requires = {name: item["requires"] for name, item in COMPONENTS.items()}
        for listed in [None, *sorted({*config.PLUGIN_CONFIG_KEYS.values(), *config.PLUGIN_LANE_KEYS.values()})]:
            given = [listed] if listed else []
            cases = [[f"top-level {key}", project(given, **{key: value})] for key, value in top.items()]
            cases += [[f"lane {key}", project(given, lanes=one_lane(key))] for key in lane]
            said = child(PARSE, given={"owners": {}, "cases": cases})
            provided = closure(listed, requires) if listed else set()
            for surface, owners in self.owners().items():
                for key, owner in owners.items():
                    with self.subTest(listed=listed, surface=surface, key=key):
                        message = said[f"{surface} {key}"]
                        if owner in provided:
                            self.assertIsNone(message)
                            continue
                        # A lane with devices and deviceRunMinutes is refused for whichever it checks first.
                        where = "" if surface == "top-level" else "ui."
                        names = [key, "devices"] if key == "deviceRunMinutes" else [key]
                        self.assertRegex(message or "", rf"^{where}({'|'.join(names)}) is the {owner} plugin's key")
                        self.assertIn(f"list {owner}", message)


class Fixtures(unittest.TestCase):
    """Packages of a fixture's own, so that each failure is seen to be reported."""

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def package(self, name, body, requires=()):
        (self.folder / f"{name}.py").write_text(
            f"from queuekeeper import plugins\nREQUIRES = {tuple(requires)!r}\ndef register():\n"
            + textwrap.indent(textwrap.dedent(body), "    "))

    def test_a_dependency_s_keys_are_not_counted_as_the_package_s_own(self):
        self.package("qk_base", "plugins.LANE_KEYS['base'] = plugins.LaneKey()\n")
        self.package("qk_mid", "plugins.CONFIG_KEYS.update(middle=print)\n", ["qk_base"])
        self.package("qk_app", "pass\n", ["qk_mid"])
        report = child(PROBE, "qk_app", folders=[self.folder])
        self.assertEqual(report["own"], [])
        self.assertEqual(report["inherited"], [["lane", "base"], ["top-level", "middle"]])

    def test_registering_a_dependency_s_key_again_is_the_package_s_own_even_behind_a_guard(self):
        body = "if 'base' not in plugins.LANE_KEYS: plugins.LANE_KEYS['base'] = plugins.LaneKey()\n"
        self.package("qk_base", body)
        self.package("qk_app", body, ["qk_base"])
        self.assertEqual(child(PROBE, "qk_app", folders=[self.folder])["own"], [["lane", "base"]])

    def test_each_direction_of_drift_is_reported(self):
        def found(owners={"a": "qk_a"}, registered=(("qk_a", "a"),), core=("name",), schema=("name", "a")):
            return drift("lane", owners, list(registered), core, schema)

        self.assertEqual(found(), [])
        for case, lines, expected in [
                ("missing", found(registered=()), ["missing: config.PLUGIN_LANE_KEYS says qk_a adds the lane key a,"]),
                ("unexpected", found(registered=[("qk_a", "a"), ("qk_b", "b")]),
                 ["unexpected: qk_b registers the lane key b,"]),
                ("duplicated", found(registered=[("qk_a", "a"), ("qk_b", "a")]),
                 ["duplicated: the lane key a is registered more than once, by qk_a, qk_b:"]),
                ("twice by its owner", found(registered=[("qk_a", "a"), ("qk_a", "a")]),
                 ["duplicated: the lane key a is registered more than once, by qk_a, qk_a:"]),
                ("core's and a plugin's", found(core=("name", "a")), ["duplicated: the lane key a is both"]),
                ("misattributed", found(registered=[("qk_b", "a")]),
                 ["misattributed: qk_b registers the lane key a,"]),
                ("schema lacks", found(schema=("name",)), [f"schema: {SCHEMA.name} lacks the lane key a,"]),
                ("schema adds", found(schema=("name", "a", "z")), [f"schema: {SCHEMA.name} lists the lane key z,"])]:
            with self.subTest(case):
                self.assertEqual(len(lines), len(expected), lines)
                for line, start in zip(lines, expected): self.assertTrue(line.startswith(start), line)

    def test_a_lane_key_the_schema_gives_no_command_lane_is_not_listed(self):
        schema = json.loads(SCHEMA.read_text())
        lane = schema["properties"]["lanes"]["additionalProperties"]
        for form in lane["oneOf"]: form["propertyNames"]["enum"] = [k for k in form["propertyNames"]["enum"]
                                                                    if k != "display"]
        self.assertNotIn("display", schema_keys(schema)["lane"])

    def test_a_transitive_dependency_s_key_comes_with_the_package_that_needs_it(self):
        for name, key, requires in [("qk_base", "base", ()), ("qk_mid", "middle", ("qk_base",)),
                                    ("qk_app", "top", ("qk_mid",))]:
            self.package(name, f"plugins.LANE_KEYS['{key}'] = plugins.LaneKey()\n", requires)
        owners = {"lane": {"base": "qk_base", "middle": "qk_mid", "top": "qk_app"}}

        def project(listed):
            return {"schemaVersion": 1, "name": "Project", "plugins": listed,
                    "lanes": {"ui": {"command": ["true"], "base": True}}}

        said = child(PARSE, folders=[self.folder], given={"owners": owners, "cases": [
            ["without", project([])], ["with", project(["qk_app"])]]})
        self.assertIn("ui.base is the qk_base plugin's key", said["without"])
        self.assertIsNone(said["with"])

    def test_a_project_s_own_hooks_still_add_a_lane_key(self):
        # A plugin in a folder of the project's is loaded by the command (cli.perform), not by parse, and no table of
        # the core's names its keys.
        self.package("qk_local", """\
            class Flavor(plugins.LaneKey):
                def check(self, name, lane):
                    if lane["flavor"] != "plain": raise ValueError(f"{name}.flavor must be plain")
            plugins.LANE_KEYS["flavor"] = Flavor()
            """)
        said = child("""
import json, sys
from queuekeeper import config, plugins

def parse(flavor):
    try: config.parse(json.dumps({"schemaVersion": 1, "name": "Project",
                                  "lanes": {"ui": {"command": ["true"], "flavor": flavor}}}))
    except ValueError as error: return str(error)

before = parse("plain")
plugins.load([("qk_local", sys.argv[1])])
print(json.dumps([before, parse("plain"), parse("sour")]))
""", str(self.folder))
        self.assertEqual(said, ["Invalid lane ui", None, "ui.flavor must be plain"])


if __name__ == "__main__":
    unittest.main()

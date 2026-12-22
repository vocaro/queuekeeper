"""Which component owns each test, package initializer and helper under tests/, and that none reaches a component
its owner may not depend on, however many helpers lie between (doc/developer_guide.md, "Who owns a test or a helper").

Ownership comes from queuekeeper-workspace.json, the folder a file is in, a fixture's REGISTERS and a module's USES,
never from a list of the tests here. The source is read, not imported, so an import is seen wherever it is in a file,
and a module loaded from a file or named in a program a test starts is not seen.
"""
import ast
import json
from pathlib import Path
import unittest

import host_isolation  # noqa: F401 -- first, as every test module
from test_support import boundaries

ROOT = Path(__file__).resolve().parents[2]
COMPONENTS = json.loads((ROOT / "queuekeeper-workspace.json").read_text())
CORE = "queuekeeper"
MANDATORY = "host_isolation"   # protects the Mac in every test, so it depends on the core alone and registers nothing
HELPERS = "test_support"


class File:
    """One Python file under tests/, by its path there."""

    def __init__(self, path, source):
        parts = path.removesuffix(".py").split("/")
        self.path, self.folder = path, parts[0] if len(parts) > 1 else ""
        self.initializer, self.stem = parts[-1] == "__init__", parts[-1]
        self.name = ".".join(parts[:-1] if self.initializer else parts)
        self.helper = not self.initializer and (self.folder == HELPERS or not self.stem.startswith("test"))
        module = boundaries.Module(self.name, path, self.initializer, source)
        self.names = boundaries.Names(module)

    def declarations(self):
        """{REGISTERS or USES: the expression the module assigns it at its top level}."""
        return {target.id: node.value for node in self.names.tree.body if isinstance(node, ast.Assign)
                for target in node.targets if isinstance(target, ast.Name) and target.id in ("REGISTERS", "USES")}


def closure(components, workspace):
    """The core, components and everything they require."""
    found, waiting = {CORE}, list(components)
    while waiting:
        each = waiting.pop()
        if each in found: continue
        found.add(each)
        waiting.extend(workspace.get(each, {}).get("requires", []))
    return found


def features(workspace):
    """{visibility feature: its component}: the one classification of the features."""
    return {item["visibility"]: name for name, item in workspace.items() if item.get("visibility")}


def listed(components):
    return ", ".join(sorted(components))


class Tests:
    """The files under tests/, given as {path under tests/: source}."""

    def __init__(self, sources, workspace=COMPONENTS):
        self.workspace = workspace
        self.files = {each.name: each for each in (File(path, source) for path, source in sorted(sources.items()))}
        self.direct, self.local, self.unreadable = {}, {}, []
        for name, file in self.files.items():
            direct, local = [], []
            for line, target in file.names.imports:
                if not isinstance(target, str): continue
                if target.split(".")[0] in workspace: direct.append((line, target))
                parts = target.split(".")
                while parts and ".".join(parts) not in self.files: parts.pop()
                # Importing a module runs its packages' initializers first.
                local.extend((line, ".".join(parts[:count])) for count in range(1, len(parts) + 1)
                             if ".".join(parts[:count]) in self.files and ".".join(parts[:count]) != name)
            self.direct[name], self.local[name] = direct, local
        self.declared = {}
        for name in self.files:
            for word in self.files[name].declarations(): self.declaration(name, word)

    def declaration(self, name, word, seen=()):
        """The components a module's REGISTERS or USES names, or None where it has none. A declaration is a tuple of
        names, which may spread or be another fixture's REGISTERS."""
        if (name, word) in self.declared: return self.declared[name, word]
        file = self.files[name]
        node = file.declarations().get(word)
        if node is None or (name, word) in seen: return None

        def read(node):
            if isinstance(node, (ast.Tuple, ast.List)):
                return [each for part in node.elts for each in read(part)]
            if isinstance(node, ast.Starred): return read(node.value)
            if boundaries.literal(node) in self.workspace: return [node.value]
            if isinstance(node, ast.Attribute):
                module, _, other = (file.names.of(node) or "").rpartition(".")
                if module in self.files and other in ("REGISTERS", "USES"):
                    found = self.declaration(module, other, (*seen, (name, word)))
                    if found is not None: return found
            self.unreadable.append(f"tests/{file.path}:{node.lineno}: {word} must be a tuple of components that "
                                   f"queuekeeper-workspace.json names, or another fixture's REGISTERS")
            return []

        self.declared[name, word] = read(node)
        return self.declared[name, word]

    def owner(self, file):
        """(the components file may depend on, what it takes that from and what to do instead), or (None, why) for a
        file that has no owner."""
        core = {CORE}
        if file.name == MANDATORY:
            return core, ("host isolation is mandatory and registers nothing: it depends on the core alone, and a "
                          "plugin's registration belongs in a fixture under tests/test_support")
        if file.helper:
            declared = [each for word in ("REGISTERS", "USES") for each in (self.declaration(file.name, word) or [])]
            if not file.declarations():
                return None, ("a helper declares its owner: add USES = () for one that depends on the core alone, "
                              "or name the components it depends on; a fixture that registers plugins names them in "
                              "REGISTERS")
            allowed = closure(declared, self.workspace)
            return allowed, (f"its declaration allows {listed(allowed)}: name the component in USES only if the "
                             f"helper belongs to it, else move what needs it into a helper that does")
        if file.folder == HELPERS or not file.folder:
            return core, "the initializer of shared support code depends on the core alone"
        suite = [name for name, item in self.workspace.items() if item["tests"] == f"tests/{file.folder}"]
        if len(suite) == 1:
            allowed = closure(suite, self.workspace)
            return allowed, (f"tests/{file.folder} belongs to {suite[0]}, which may depend on {listed(allowed)}: move "
                             f"the test to the owner's suite, or to tests/integration if it covers both")
        if file.folder == "core":
            return core, ("tests/core depends on the core alone: move the test to the component's suite, or to "
                          "tests/integration with its fixture")
        uses = self.declaration(file.name, "USES") if "USES" in file.declarations() else None
        if suite:   # a folder several features share
            if file.initializer:
                return core, (f"tests/{file.folder}/__init__.py runs before every feature's tests, so it depends on "
                              f"the core alone")
            if uses is None:
                named = [component for feature, component in features(self.workspace).items()
                         if file.stem == f"test_{feature}" or file.stem.startswith(f"test_{feature}_")]
                if not named:
                    return None, (f"a test in tests/{file.folder} takes its owner from its name, test_FEATURE.py or "
                                  f"test_FEATURE_*.py ({listed(features(self.workspace))}), or declares USES: the "
                                  f"feature's package, several for a composition test, or () for the core alone")
                uses = named
            allowed = closure(uses, self.workspace)
            return allowed, (f"its owner may depend on {listed(allowed)}: a feature depends on no sibling, and a "
                             f"test that composes features names them all in USES")
        requested = [each for _line, name in self.local[file.name]
                     for each in (self.declaration(name, "REGISTERS") or [])]
        allowed = closure([*requested, *(uses or [])], self.workspace)
        return allowed, (f"it asks for {listed(allowed)}: import the fixture from tests/test_support that registers "
                         f"the component, or, for a test that must not register it, name it in USES")

    def reached(self, name):
        """{component: (line in name's file, the modules from name to the one that imports it, the import)} by the
        shortest chain of imports."""
        found, seen, waiting = {}, {name}, [(name, (name,), None)]
        for each, chain, line in waiting:   # appended to as it is walked: breadth first
            registered = self.declaration(each, "REGISTERS") or []
            for at, target in [*self.direct[each], *((None, plugin) for plugin in (registered if line else []))]:
                found.setdefault(target.split(".")[0], (line or at, chain, target))
            for at, module in self.local[each]:
                if module not in seen:
                    seen.add(module)
                    waiting.append((module, (*chain, module), line or at))
        return found

    def violations(self):
        """A line for each file with no owner and each component a file reaches that its owner may not depend on."""
        found = []
        for name, file in self.files.items():
            allowed, why = self.owner(file)
            if allowed is None:
                found.append(f"tests/{file.path}: {name} has no owner: {why}")
                continue
            for component, (line, chain, target) in sorted(self.reached(name).items()):
                if component not in allowed:
                    found.append(f"tests/{file.path}:{line}: {' -> '.join((*chain, target))}: {why}")
        return self.unreadable + found


class Ownership(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Read here, not as the module loads: a function map selects a class by the files it opens and the folders it
        # lists (function_map), so a change to a helper or an initializer, or a new one, runs this class.
        tests = ROOT / "tests"
        cls.tests = Tests({path.relative_to(tests).as_posix(): path.read_text() for path in tests.rglob("*.py")})

    def test_no_test_initializer_or_helper_reaches_what_its_owner_may_not(self):
        found = self.tests.violations()
        self.assertEqual(found, [], "\n" + "\n".join(found) +
                         '\n(doc/developer_guide.md, "Who owns a test or a helper")')


# A small tree for the controls, under the workspace's real components.
BASE = {
    "host_isolation.py": "",
    "test_support/__init__.py": "",
    "test_support/neutral.py": "import host_isolation\nfrom queuekeeper import cli\nUSES = ()\n",
    "test_support/desktop_host.py": "import queuekeeper_mac_desktop\nREGISTERS = ('queuekeeper_mac_desktop',)\n",
    "test_support/mobile_host.py": "from test_support import desktop_host\nimport queuekeeper_mobile\n"
                                   "REGISTERS = (*desktop_host.REGISTERS, 'queuekeeper_mobile')\n",
}


def found(files):
    return Tests({**BASE, **files}).violations()


class Controls(unittest.TestCase):
    def assert_one(self, files, *said):
        lines = found(files)
        self.assertEqual(len(lines), 1, lines)
        for each in said: self.assertIn(each, lines[0])

    def test_an_initializer_may_not_load_what_its_component_does_not_require(self):
        self.assert_one({"mac_desktop/__init__.py": "from test_support import mobile_host\n"},
                        "tests/mac_desktop/__init__.py:1", "test_support.mobile_host -> queuekeeper_mobile",
                        "belongs to queuekeeper_mac_desktop")
        self.assert_one({"visibility/__init__.py": "import queuekeeper_watch\n"}, "the core alone")

    def test_a_chain_of_helpers_is_followed_to_the_plugin(self):
        self.assert_one({"test_support/outer.py": "USES = ('queuekeeper_apple',)\nfrom test_support import inner\n",
                         "test_support/inner.py": "USES = ('queuekeeper_apple',)\ndef f():\n"
                                                  "    from queuekeeper_apple import devices\n",
                         "unity/test_thing.py": "import host_isolation\nfrom test_support.outer import x\n"},
                        "tests/unity/test_thing.py:2",
                        "unity.test_thing -> test_support.outer -> test_support.inner -> queuekeeper_apple",
                        "belongs to queuekeeper_unity")

    def test_a_helper_that_reaches_beyond_its_declaration_fails(self):
        self.assert_one({"test_support/quiet.py": "USES = ()\nimport queuekeeper_unity\n"},
                        "tests/test_support/quiet.py:2", "its declaration allows queuekeeper:")

    def test_a_core_test_may_not_reach_a_plugin_even_through_a_fixture(self):
        self.assert_one({"core/test_thing.py": "from test_support import desktop_host\n"},
                        "core.test_thing -> test_support.desktop_host -> queuekeeper_mac_desktop", "tests/core")
        self.assert_one({"core/test_thing.py": "USES = ('queuekeeper_unity',)\n"
                                               "import importlib\nimportlib.import_module('queuekeeper_unity')\n"},
                        "tests/core")

    def test_a_visibility_test_may_not_reach_a_sibling(self):
        self.assert_one({"visibility/test_notify.py": "import queuekeeper_notify\nfrom test_support import panel\n",
                         "test_support/panel.py": "USES = ('queuekeeper_dashboard',)\nimport queuekeeper_dashboard\n"},
                        "visibility.test_notify -> test_support.panel -> queuekeeper_dashboard",
                        "no sibling")

    def test_a_new_helper_and_a_new_visibility_test_need_an_owner(self):
        self.assert_one({"test_support/new.py": "from queuekeeper import cli\n"},
                        "tests/test_support/new.py: test_support.new has no owner", "USES = ()", "REGISTERS")
        self.assert_one({"apple/fixture_data.py": ""}, "apple.fixture_data has no owner")
        self.assert_one({"visibility/test_new.py": "import queuekeeper_watch\n"},
                        "visibility.test_new has no owner", "test_FEATURE.py", "dashboard, notify, watch")

    def test_a_declaration_names_components(self):
        for declaration in ("USES = ('queuekeeper_aple',)", "USES = tuple(NAMES)", "USES = 3"):
            with self.subTest(declaration):
                self.assertIn("must be a tuple of components", found({"test_support/new.py": declaration})[0])

    def test_host_isolation_depends_on_the_core_alone_and_so_does_what_imports_it(self):
        lines = found({"host_isolation.py": "import queuekeeper_mac_desktop\n", "core/test_thing.py":
                       "import host_isolation\n"})
        self.assertIn("host isolation is mandatory", "\n".join(lines))
        self.assertIn("core.test_thing -> host_isolation -> queuekeeper_mac_desktop", "\n".join(lines))

    def test_declared_dependencies_neutral_helpers_and_composition_pass(self):
        for files in (
                {"mobile/__init__.py": "from test_support import mobile_host\n",
                 "mobile/test_thing.py": "import queuekeeper_mobile\nfrom queuekeeper_mac_desktop import keychain\n"
                                         "from test_support import neutral\n"},
                {"core/test_thing.py": "import host_isolation\nfrom test_support import neutral\n"},
                {"integration/test_thing.py": "from test_support import mobile_host\nimport queuekeeper_mobile\n"},
                {"integration/test_thing.py": "USES = ('queuekeeper_unity',)\nimport queuekeeper_unity\n"},
                {"test_support/both.py": "from test_support import mobile_host\nREGISTERS = mobile_host.REGISTERS\n"},
                {"visibility/test_watch_view.py": "import queuekeeper_watch\n"},
                {"visibility/test_composed.py": "USES = ('queuekeeper_watch', 'queuekeeper_notify')\n"
                                                "import queuekeeper_watch, queuekeeper_notify\n"},
                {"visibility/test_switch.py": "USES = ()\nfrom queuekeeper import visibility\n"}):
            with self.subTest(files=files): self.assertEqual(found(files), [])


if __name__ == "__main__":
    unittest.main()
